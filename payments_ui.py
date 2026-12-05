"""Оплата в Telegram: ссылки родителям после ✅, отчёт в группе, поллер статусов, ответы «сколько / оплатила?».

Логика платежей — в payments.py; здесь только сообщения.
"""
import json
import logging
import threading

import agent
import agent_ui
import billing
import db
import fmt
import mcp_client
import onboarding
import payments
import tg

log = logging.getLogger(__name__)

POLL_EVERY = 15
_poller: threading.Thread | None = None
_stop = threading.Event()


def _month(bill) -> str:
    return fmt.MONTHS[int(bill["month"][5:7]) - 1]


def _section(bill):
    return db.one("SELECT * FROM sections WHERE id = ?", (bill["section_id"],))


# ---------- после ✅ тренера ----------

def dispatch_bill(bill_id: int, coach_id: int, retry: bool = False) -> None:
    """Ссылки → письма родителям → отчёт в группе → сводка тренеру. retry — дослать недостающие.
    У кого есть включённая сохранённая карта — ссылку не создаём, а предлагаем тренеру автоплатёж."""
    bill = billing.get_bill(bill_id)
    sec = _section(bill)
    try:
        skip = agent.autopay_pending_members(bill_id)
        links, problems = payments.issue_bill(bill_id, coach_id, skip)
        if retry:
            # Досылка: письма только тем, кому не дошло, и по ссылкам, созданным сейчас. Готовые ссылки —
            # из БД (ensure_link возвращает существующий платёж), новых платежей на них не создаём.
            members = {m for m, link in links.items() if link.created}
            letters, undelivered = send_to_parents(bill_id, members, parents=undelivered_parents(bill_id))
        else:
            members = {r["member_id"] for r in billing.bill_lines(bill_id)} - skip
            letters, undelivered = send_to_parents(bill_id, members)
        _ask_missing_phones(links)
        post_report(bill_id)
    except Exception as e:
        log.exception("Отправка счёта %s", bill_id)
        _dm(sec["owner_tg_id"], f"Не получилось отправить счёт за {_month(bill)}: {mcp_client.short_error(e)}")
        return
    paid_links = sum(1 for link in links.values() if link.payment is not None)
    text = (f"Счёт за {_month(bill)} {'дослан' if retry else 'отправлен'}: писем родителям {letters}, "
            f"ссылок на оплату {paid_links}. Отчёт об оплатах — {'ниже' if _in_dm(sec) else 'в группе'}.")
    if problems:
        text += "\n\n⚠️ Без ссылки:\n" + "\n".join(problems)
    if undelivered:
        text += "\n\nНе смог написать в личку: " + ", ".join(undelivered)
    markup = None
    if problems or undelivered:
        label = "🔁 Дослать" if undelivered else "🔁 Создать недостающие ссылки"
        markup = {"inline_keyboard": [[{"text": label, "callback_data": f"b:{bill_id}:retry"}]]}
    _dm(sec["owner_tg_id"], text, markup)
    if skip:
        pid, created = agent.propose(sec["id"], "autopay", {"bill_id": bill_id})
        if created:
            agent_ui.send_proposal(pid)


def _in_dm(sec) -> bool:
    return sec["chat_id"] == sec["owner_tg_id"]       # демо-секция: отчёт идёт в ту же личку


def _dm(tg_id: int, text: str, markup=None) -> bool:
    try:
        tg.send(tg_id, text, markup=markup)
        return True
    except tg.TelegramError as e:
        log.warning("Личка %s: %s", tg_id, e)
        return False


def parent_message(bill, rows: list, heading: str) -> tuple[str, dict | None, bool]:
    """Текст с расшифровкой по детям + url-кнопки неоплаченных. → (текст, клавиатура, нужен_телефон)."""
    lines, buttons, need_phone, saves_card = [heading, ""], [], False, False
    for r in rows:
        text = f"{billing.line_text(r['line'])} → {fmt.rub(r['amount_kop'])}"
        pay = r["payment"]
        if r["amount_kop"] <= 0:
            text += " — платить не нужно"
        elif pay is not None and pay["status"] == "succeeded":
            text += " ✅ оплачено"
        elif pay is not None and pay["autopay"]:
            text += " ⏳ списываем с сохранённой карты"
        elif pay is not None and pay["url"]:
            text += " ⏳ не оплачено"
            buttons.append([{"text": f"Оплатить: {r['name']} — {fmt.rub(r['amount_kop'])}", "url": pay["url"]}])
            saves_card = saves_card or not payments.autopay_opted_out(r["member_id"], pay["payer_tg_id"])
        else:
            text += f" — {r.get('why') or 'ссылка пока не готова'}"
            need_phone = need_phone or r.get("error") == "no_phone"
        lines.append(text)
    if buttons:
        lines += ["", "Оплата по кнопке, чек придёт на телефон."]
        if saves_card:
            lines.append("Карта сохранится для оплаты следующих месяцев — списание только после подтверждения "
                         "тренера. Отключить: /autopay off")
    return "\n".join(lines), ({"inline_keyboard": buttons} if buttons else None), need_phone


def _undelivered_key(bill_id: int) -> str:
    return f"bill_undelivered:{bill_id}"


def undelivered_parents(bill_id: int) -> set:
    """tg_id родителей, которым письмо по счёту не дошло (для «Дослать»)."""
    return set(json.loads(db.kv_get(_undelivered_key(bill_id), "[]")))


def send_to_parents(bill_id: int, members: set | None = None, heading: str | None = None,
                    parents: set | None = None) -> tuple[int, list]:
    """Каждому родителю — одно сообщение про всех его детей. members — только эти дети (досылка);
    parents — этим родителям письмо целиком (про всех их детей), даже если детей нет в members."""
    bill = billing.get_bill(bill_id)
    sec = _section(bill)
    by_parent: dict[int, list] = {}
    names: dict[int, str] = {}
    for r in payments.bill_status(bill_id):
        for g in payments.guardians(r["member_id"]):
            if members is not None and r["member_id"] not in members and g["tg_id"] not in (parents or ()):
                continue
            by_parent.setdefault(g["tg_id"], []).append(r)
            names[g["tg_id"]] = g["name"] or str(g["tg_id"])
    letters, undelivered, failed, delivered = 0, [], set(), set()
    for tg_id, rows in by_parent.items():
        text, markup, _ = parent_message(bill, rows, heading or f"Счёт «{sec['title']}» за {_month(bill)}:")
        if _dm(tg_id, text, markup):
            letters += 1
            delivered.add(tg_id)
        else:
            undelivered.append(names[tg_id])
            failed.add(tg_id)
    if failed or delivered:
        db.kv_set(_undelivered_key(bill_id), json.dumps(sorted((undelivered_parents(bill_id) - delivered) | failed)))
    if letters:
        db.audit("bill_letters_sent", sec["id"], None, {"bill_id": bill_id, "letters": letters,
                                                         "undelivered": len(undelivered)})
    return letters, undelivered


def _ask_missing_phones(links: dict) -> None:
    for member_id, link in links.items():
        if link.error == "no_phone":
            for g in payments.guardians(member_id):
                if not g["phone"]:
                    try:
                        tg.send(g["tg_id"], "Чтобы прислать ссылку на оплату, нужен номер телефона для чека.\n"
                                + onboarding.PHONE_TEXT, markup=onboarding.PHONE_KEYBOARD)
                    except tg.TelegramError as e:
                        log.warning("Запрос телефона %s: %s", g["tg_id"], e)


# ---------- отчёт в группе ----------

def post_report(bill_id: int) -> None:
    """Одно сообщение на счёт: первый раз — новое, дальше — editMessageText."""
    bill = billing.get_bill(bill_id)
    sec = _section(bill)
    text = payments.report_text(bill_id)
    message_id = payments.report_message_id(bill_id)
    if message_id:
        try:
            tg.edit(sec["chat_id"], message_id, text)
            return
        except tg.TelegramError as e:
            if "not modified" in str(e):
                return
            log.warning("Отчёт %s: %s — пишу новый", bill_id, e)
    msg = tg.send(sec["chat_id"], text)
    db.audit("bill_report_posted", sec["id"], None, {"bill_id": bill_id, "message_id": msg.get("message_id")})


# ---------- поллер ----------

def start_poller() -> None:
    global _poller
    if _poller is not None and _poller.is_alive():
        return
    _stop.clear()
    _poller = threading.Thread(target=_poll_loop, daemon=True, name="payments-poller")
    _poller.start()
    log.info("Поллер платежей: раз в %d с", POLL_EVERY)


def stop_poller() -> None:
    _stop.set()


def _poll_loop() -> None:
    while not _stop.is_set():
        try:
            for event in payments.poll_once():
                try:
                    handle_event(*event)
                except Exception:
                    log.exception("Событие платежа %s", event[0])
        except Exception:
            log.exception("Поллер платежей")
        _stop.wait(POLL_EVERY)


def handle_event(kind: str, payment, paid_kop) -> None:
    bill = billing.get_bill(payment["ref_id"]) if payment["kind"] == "bill" else None
    month = _month(bill) if bill else ""
    if kind == "succeeded" and payment["autopay"]:
        card = db.one("SELECT title FROM saved_methods WHERE member_id = ? AND payer_tg_id = ?",
                      (payment["member_id"], payment["payer_tg_id"]))
        card_text = f"с карты {card['title']}" if card and card["title"] else "с сохранённой карты"
        _dm(payment["payer_tg_id"], f"Списали {fmt.rub(paid_kop)} {card_text}"
                                    f"{' за ' + month if month else ''} ({payment['name']}), чек на телефон. "
                                    f"Отключить автоплатёж: /autopay off")
        if bill:
            post_report(bill["id"])
    elif kind == "succeeded":
        for g in payments.guardians(payment["member_id"]):
            _dm(g["tg_id"], f"✅ Оплата получена: {payment['name']}{', ' + month if month else ''} — "
                            f"{fmt.rub(paid_kop)}. Чек придёт на телефон.")
        if bill:
            post_report(bill["id"])
    elif kind == "mismatch":
        sec = db.one("SELECT * FROM sections WHERE id = ?", (payment["section_id"],))
        _dm(sec["owner_tg_id"], f"⚠️ {payment['name']}{', ' + month if month else ''}: оплачено {fmt.rub(paid_kop)} "
                                f"вместо {fmt.rub(payment['amount_kop'])}. Проверьте в личном кабинете ЮKassa.")
    elif kind == "canceled" and payment["autopay"] and bill:
        autopay_fallback(bill["id"], payment["member_id"], "ЮKassa отклонила списание")
    elif kind == "canceled":
        log.info("Платёж %s отменён — при следующем запросе будет новая ссылка", payment["yk_id"])


def autopay_fallback(bill_id: int, member_id: int, why: str) -> None:
    """Автоплатёж не прошёл → обычная ссылка родителю и строка тренеру."""
    bill = billing.get_bill(bill_id)
    sec = _section(bill)
    link = payments.ensure_link(bill_id, member_id)
    name = db.one("SELECT name FROM members WHERE id = ?", (member_id,))["name"]
    if link.payment is not None:
        send_to_parents(bill_id, {member_id}, heading=f"Списать с сохранённой карты не получилось ({why}). "
                                                      f"Оплатите, пожалуйста, по ссылке — «{sec['title']}» "
                                                      f"за {_month(bill)}:")
        _dm(sec["owner_tg_id"], f"{name}: автоплатёж не прошёл ({why}) — отправил родителю ссылку.")
    else:
        _dm(sec["owner_tg_id"], f"{name}: автоплатёж не прошёл ({why}), ссылку создать не вышло — {link.text}")


# ---------- «Сколько за декабрь?», «Я оплатила?» ----------

NOT_READY = {
    "paid": "Счёт за {m} ещё не выставлен — оплачивать пока нечего. Пришлю, когда тренер его подтвердит.",
    "how_to_pay": "Оплата — по личной ссылке ЮKassa (карта или СБП), номер карты не нужен. "
                  "Ссылку пришлю сюда, когда тренер подтвердит счёт за {m}.",
    "amount": "Счёт за {m} ещё не готов — пришлю сюда, как только тренер его подтвердит.",
}
HEADINGS = {
    "paid": "Оплата за {m}:",
    "how_to_pay": "Оплата — по личной ссылке ЮKassa (карта или СБП), номер карты не нужен. Счёт за {m}:",
    "amount": "Счёт «{t}» за {m}:",
}
PARENT_WHY = {
    "no_phone": "ссылку пришлю, как только получу ваш телефон для чека",
    "creating": "ссылка создаётся, спросите ещё раз через минуту",
    "failed": "ЮKassa сейчас не ответила, спросите ещё раз чуть позже",
}


def answer_bill(sec, sender_id: int, sender_children: list, question: dict, current_year: int):
    """→ (текст, клавиатура, нужен_телефон). Цифры — только из БД, LLM их не пишет."""
    month = fmt.month_title(question["month"], current_year)
    topic = question["topic"] if question["topic"] in NOT_READY else "amount"
    bill = payments.bill_for_month(sec["id"], question["month"])
    if bill is None or bill["status"] == "draft":
        return NOT_READY[topic].format(m=month), None, False
    rows = [r for r in payments.bill_status(bill["id"]) if r["member_id"] in sender_children]
    if not rows:
        return (f"В счёте за {month} нет ваших детей. Если это ошибка — откройте ссылку-приглашение от тренера.",
                None, False)
    for r in rows:
        if r["amount_kop"] > 0 and (r["payment"] is None or not r["payment"]["url"]) and \
                (r["payment"] is None or r["payment"]["status"] != "succeeded"):
            link = payments.ensure_link(bill["id"], r["member_id"])
            r["payment"] = link.payment
            r["error"] = link.error
            r["why"] = PARENT_WHY.get(link.error, link.text)
    heading = HEADINGS[topic].format(m=month, t=sec["title"])
    return parent_message(bill, rows, heading)
