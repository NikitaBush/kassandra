"""Исполнение решений разбора: запись пропусков, вопросы автору и тренеру, кнопки ✅/✏️.

Всё, что меняет данные по слову LLM, либо проходит проверки в llm_parse.resolve, либо ждёт ✅ тренера.
Отложенные вопросы хранятся в proposals (ref = JSON с данными), кнопки идемпотентны:
повторное нажатие упирается в status <> 'proposed'.

callback_data: 'p:<proposal_id>:<member_id|a>' — ответ автора «Кого именно?»
               'k:<proposal_id>:y|n'          — ✅/✏️ тренера
"""
import html
import json
import logging
import re
from datetime import date, datetime

import callbacks
import commands
import db
import fmt
import agent_ui
import llm_parse
import onboarding
import payments_ui
import section
import tg

log = logging.getLogger(__name__)


# ---------- контекст для разбора ----------

def build_ctx(section_id: int, user: dict, now: datetime | None = None) -> llm_parse.Ctx:
    sec = db.one("SELECT * FROM sections WHERE id = ?", (section_id,))
    sched = section.schedule(section_id)
    children = [llm_parse.Child(m["id"], m["name"], frozenset(section.member_days(m["id"])))
                for m in section.members(section_id)]
    own = [r["member_id"] for r in db.q(
        "SELECT g.member_id FROM guardians g JOIN members m ON m.id = g.member_id "
        "WHERE g.tg_id = ? AND m.section_id = ? AND m.active = 1", (user["id"], section_id))]
    cancels = {date.fromisoformat(r["day"]) for r in db.q(
        "SELECT day FROM cancellations WHERE section_id = ?", (section_id,))}
    name = " ".join(x for x in (user.get("first_name"), user.get("last_name")) if x) or user.get("username") or ""
    return llm_parse.Ctx(now=now or datetime.now(), schedule=sched, children=children, sender_id=user["id"],
                         sender_children=own, is_coach=sec["owner_tg_id"] == user["id"], sender_name=name,
                         in_dm=sec["chat_id"] == sec["owner_tg_id"],
                         cancellations=cancels)


# ---------- proposals ----------

def _new_proposal(section_id: int, kind: str, payload: dict) -> int:
    ref = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
    db.run("INSERT OR IGNORE INTO proposals (section_id, kind, ref) VALUES (?, ?, ?)", (section_id, kind, ref))
    return db.one("SELECT id FROM proposals WHERE section_id = ? AND kind = ? AND ref = ?",
                  (section_id, kind, ref))["id"]


def _take_proposal(pid: int, status: str):
    """proposed → status ровно один раз. → строка proposals или None, если уже обработано."""
    with db.transaction():
        row = db.one("SELECT * FROM proposals WHERE id = ?", (pid,))
        if row is None or row["status"] != "proposed":
            return None
        db.run("UPDATE proposals SET status = ? WHERE id = ? AND status = 'proposed'", (status, pid))
    return row


# ---------- исполнение ----------

def execute(result: llm_parse.Result, parsed: dict, sec, message: dict, ctx: llm_parse.Ctx) -> None:
    chat_id, msg_id = message["chat"]["id"], message.get("message_id")
    a = result.action
    if a == "ignore":
        return
    if a == "info":
        tg.send(chat_id, result.reply, reply_to=msg_id)
    elif a == "record":
        saved = save_absences(sec["id"], result.records, result.source, ctx.sender_id, msg_id, parsed.get("reason"))
        if len(saved) == len(result.records):
            text = result.reply
        else:
            done = {(m, d) for m, d in saved}
            new = [r for r in result.records if (r[0], r[1].isoformat()) in done]
            old = [r for r in result.records if (r[0], r[1].isoformat()) not in done]
            lines = [f"Записал: {llm_parse.records_text(ctx, new)} ✓"] if new else []
            lines.append(f"Уже было записано: {llm_parse.records_text(ctx, old)}")
            text = "\n".join(lines + result.notes)
        tg.send(chat_id, text, reply_to=msg_id)
    elif a == "ask_parent":
        _ask_parent(result, parsed, sec, message, ctx)
    elif a in ("ask_coach", "confirm_cancel"):
        _ask_coach(result, parsed, sec, message, ctx)
    elif a == "confirm_collection":
        _confirm_collection(result, sec, message, ctx)
    elif a == "answer_bill":
        _answer_bill(result, sec, message, ctx)
    else:
        log.error("Неизвестное действие: %s", a)


def save_absences(section_id: int, records, source: str, created_by: int, tg_msg_id, reason) -> list:
    """INSERT OR IGNORE по (member_id, day). → список действительно записанных."""
    saved = []
    with db.transaction():
        for member_id, d, warned in records:
            day = d if isinstance(d, str) else d.isoformat()
            n = db.run(
                "INSERT OR IGNORE INTO absences (member_id, day, warned, source, coach_status, reason, tg_msg_id, "
                "created_by) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (member_id, day, int(warned), source, "absent" if source == "coach" else None, reason,
                 tg_msg_id, created_by))
            if n:
                saved.append((member_id, day))
        if saved:
            db.audit("absence_recorded", section_id, created_by,
                     {"records": saved, "source": source, "tg_msg_id": tg_msg_id})
    return saved


def _records_payload(records):
    return [[m, d.isoformat(), w] for m, d, w in records]


def _ask_parent(result, parsed, sec, message, ctx) -> None:
    pid = _new_proposal(sec["id"], "ask_parent", {
        "p": parsed, "author": ctx.sender_id, "chat": message["chat"]["id"], "msg": message.get("message_id"),
        "options": result.options})
    rows = [[{"text": ctx.child(i).name, "callback_data": f"p:{pid}:{i}"}] for i in result.options]
    if result.allow_all:
        rows.append([{"text": "Обоих" if len(result.options) == 2 else "Всех", "callback_data": f"p:{pid}:a"}])
    tg.send(message["chat"]["id"], result.reply, reply_to=message.get("message_id"),
            markup={"inline_keyboard": rows})


def _coach_buttons(pid: int) -> dict:
    return {"inline_keyboard": [[{"text": "✅ Да", "callback_data": f"k:{pid}:y"},
                                 {"text": "✏️ Нет", "callback_data": f"k:{pid}:n"}]]}


def coach_html(text: str) -> str:
    """Текст тренеру → HTML: всё экранируется (в нём цитата из группы), **дата** → <b>дата</b>."""
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(text, quote=False))


def _dm_owner(sec, text: str, markup=None) -> bool:
    try:
        tg.send(sec["owner_tg_id"], coach_html(text), markup=markup, html=True)
        return True
    except tg.TelegramError as e:
        log.warning("Личка тренеру недоступна: %s", e)
        return False


def _quote(message: dict, ctx) -> str:
    who = ctx.sender_name or "Кто-то"
    return f"{who} в группе: «{(message.get('text') or '')[:300]}»"


def _ask_coach(result, parsed, sec, message, ctx) -> None:
    chat_id, msg_id = message["chat"]["id"], message.get("message_id")
    actionable = bool(result.records or result.cancel_days)
    markup = None
    if actionable:
        kind = "cancel" if result.cancel_days else "absence"
        pid = _new_proposal(sec["id"], kind, {
            "records": _records_payload(result.records),
            "cancel_days": [d.isoformat() for d in result.cancel_days],
            "source": result.source, "author": ctx.sender_id, "chat": chat_id, "msg": msg_id,
            "reason": parsed.get("reason")})
        markup = _coach_buttons(pid)
    text = result.coach_text if ctx.is_coach else f"{_quote(message, ctx)}\n\n{result.coach_text}"
    delivered = _dm_owner(sec, text, markup)
    if ctx.is_coach:
        if not delivered:
            tg.send(chat_id, f"Напишите мне в личку (https://t.me/{commands.BOT_USERNAME}, «Старт») — "
                             f"туда приходят подтверждения.", reply_to=msg_id)
        return
    if delivered:
        tg.send(chat_id, "Уточню у тренера.", reply_to=msg_id)
    else:
        tg.send(chat_id, "Нужно подтверждение тренера, но не могу написать ему в личку: "
                         "тренеру нужно открыть бота и нажать «Старт».", reply_to=msg_id)


def _confirm_collection(result, sec, message, ctx) -> None:
    c = result.collection
    with db.transaction():
        cid = db.run(
            "INSERT INTO collections (section_id, title, amount_kop, deadline, status, proposed_msg) "
            "VALUES (?, ?, ?, ?, 'proposed', ?)",
            (sec["id"], c["title"], c["amount_kop"], c["deadline"].isoformat() if c["deadline"] else None,
             message.get("message_id")))
        db.audit("collection_proposed", sec["id"], ctx.sender_id,
                 {"collection_id": cid, "amount_kop": c["amount_kop"], "title": c["title"]})
    pid = _new_proposal(sec["id"], "collection", {"collection_id": cid, "chat": message["chat"]["id"]})
    text = result.coach_text if ctx.is_coach else f"{_quote(message, ctx)}\n\n{result.coach_text}"
    if _dm_owner(sec, text, _coach_buttons(pid)) and not ctx.is_coach:
        tg.send(message["chat"]["id"], "Передал тренеру — объявлю сбор после его подтверждения.",
                reply_to=message.get("message_id"))


def _answer_bill(result, sec, message, ctx) -> None:
    """Ответ лично: сумма с расшифровкой и кнопка «Оплатить» / статус оплаты — всё из БД, не из LLM."""
    text, markup, need_phone = payments_ui.answer_bill(sec, ctx.sender_id, ctx.sender_children,
                                                       result.question, ctx.today.year)
    try:
        tg.send(ctx.sender_id, text, markup=markup)
        if need_phone:
            tg.send(ctx.sender_id, onboarding.PHONE_TEXT, markup=onboarding.PHONE_KEYBOARD)
        if message["chat"]["id"] != ctx.sender_id:       # в демо-секции «чат» и есть личка
            tg.send(message["chat"]["id"], "Ответил в личку.", reply_to=message.get("message_id"))
    except tg.TelegramError:
        tg.send(message["chat"]["id"], f"Отвечу лично: откройте https://t.me/{commands.BOT_USERNAME}, "
                                       f"нажмите «Старт» и спросите ещё раз.", reply_to=message.get("message_id"))


def llm_failed(sec, message: dict, ctx, error: str) -> None:
    log.error("Не смог разобрать сообщение %s: %s", message.get("message_id"), error)
    _dm_owner(sec, f"Не смог разобрать сообщение — посмотрите сами.\n{_quote(message, ctx)}")


# ---------- кнопки ----------

@callbacks.on("p")
def on_parent_choice(cq: dict, rest: str) -> None:
    pid_s, _, choice = rest.partition(":")
    row = db.one("SELECT * FROM proposals WHERE id = ?", (int(pid_s),))
    if row is None:
        tg.answer_callback(cq["id"], "Вопрос устарел")
        return
    payload = json.loads(row["ref"])
    if cq["from"]["id"] != payload["author"]:
        tg.answer_callback(cq["id"], "Ответить может только автор сообщения", alert=True)
        return
    options = payload["options"]
    ids = options if choice == "a" else [int(choice)] if choice.isdigit() and int(choice) in options else []
    ctx = build_ctx(row["section_id"], cq["from"])
    ids = [i for i in ids if ctx.child(i)]
    if not ids:
        tg.answer_callback(cq["id"], "Вопрос устарел")
        return
    if _take_proposal(row["id"], "done") is None:
        tg.answer_callback(cq["id"], "Уже отвечено")
        return
    p = payload["p"]
    p["children"] = [{"child_id": i, "as_written": ctx.child(i).name} for i in ids]
    result = llm_parse.resolve(p, ctx)
    tg.answer_callback(cq["id"])
    msg = cq.get("message") or {}
    names = ", ".join(ctx.child(i).name for i in ids)
    if msg.get("message_id"):
        try:
            tg.edit(msg["chat"]["id"], msg["message_id"], f"{msg.get('text', 'Кого именно?')} → {names}")
        except tg.TelegramError as e:
            log.warning("edit: %s", e)
    sec = db.one("SELECT * FROM sections WHERE id = ?", (row["section_id"],))
    fake = {"chat": {"id": payload["chat"]}, "message_id": payload["msg"], "from": cq["from"], "text": ""}
    execute(result, p, sec, fake, ctx)


@callbacks.on("k")
def on_coach_decision(cq: dict, rest: str) -> None:
    pid_s, _, answer = rest.partition(":")
    row = db.one("SELECT * FROM proposals WHERE id = ?", (int(pid_s),))
    if row is None:
        tg.answer_callback(cq["id"], "Вопрос устарел")
        return
    sec = db.one("SELECT * FROM sections WHERE id = ?", (row["section_id"],))
    coach_id = cq["from"]["id"]
    if coach_id != sec["owner_tg_id"]:
        tg.answer_callback(cq["id"], "Подтверждает только тренер секции", alert=True)
        return
    approve = answer == "y"
    if _take_proposal(row["id"], "done" if approve else "rejected") is None:
        tg.answer_callback(cq["id"], "Уже обработано")
        return
    payload = json.loads(row["ref"])
    tg.answer_callback(cq["id"], "Готово" if approve else "Отменено")
    if not approve:
        if row["kind"] == "collection":
            db.run("UPDATE collections SET status = 'rejected', approved_by = ? WHERE id = ?",
                   (coach_id, payload["collection_id"]))
        db.audit("proposal_rejected", sec["id"], coach_id, {"proposal_id": row["id"], "kind": row["kind"]})
        if row["kind"] == "guardian":
            _tell(payload["user"]["id"], "Тренер не подтвердил привязку")
            _append_to_message(cq, "✏️ Не привязал.")
            return
        where = "сюда" if _in_dm(sec) else "в группе"
        _append_to_message(cq, f"✏️ Не делаю. Если нужно иначе — напишите {where}, как правильно.")
        return
    if row["kind"] == "guardian":
        _approve_guardian(cq, sec, payload, coach_id)
        return
    if row["kind"] == "absence":
        ctx = build_ctx(sec["id"], cq["from"])
        records = [(m, d, w) for m, d, w in payload["records"]]
        save_absences(sec["id"], records, payload["source"], payload["author"], payload["msg"], payload.get("reason"))
        recs = llm_parse.records_text(ctx, [(m, date.fromisoformat(d), w) for m, d, w in records])
        tg.send(payload["chat"], f"Записал (подтвердил тренер): {recs} ✓", reply_to=payload["msg"])
        _append_to_message(cq, "✅ Записал.")
    elif row["kind"] == "cancel":
        days = payload["cancel_days"]
        with db.transaction():
            for d in days:
                db.run("INSERT OR IGNORE INTO cancellations (section_id, day, reason) VALUES (?, ?, ?)",
                       (sec["id"], d, payload.get("reason")))
            db.audit("sessions_canceled", sec["id"], coach_id, {"days": days})
        days_text = ", ".join(fmt.day_short(date.fromisoformat(d)) for d in days)
        noun = "Занятие" if len(days) == 1 else "Занятия"
        verb = "отменено" if len(days) == 1 else "отменены"
        tg.send(sec["chat_id"], f"{noun} {days_text} {verb}. В счёт за месяц не войдёт.")
        _append_to_message(cq, "✅ Отменил." if _in_dm(sec) else "✅ Отменил и написал в группу.")
        agent_ui.after_cancel(sec["id"], days)      # уже оплачено? → предложит тренеру возврат
    elif row["kind"] == "collection":
        c = db.one("SELECT * FROM collections WHERE id = ?", (payload["collection_id"],))
        text = f"Сбор «{c['title']}»: {fmt.rub(c['amount_kop'])} с человека"
        if c["deadline"]:
            text += f", до {fmt.day_short(date.fromisoformat(c['deadline']))}"
        posted = tg.send(sec["chat_id"], text + ". Тренер подтвердил.")
        db.run("UPDATE collections SET status = 'approved', approved_by = ?, message_id = ? WHERE id = ?",
               (coach_id, posted.get("message_id"), c["id"]))
        db.audit("collection_approved", sec["id"], coach_id, {"collection_id": c["id"]})
        _append_to_message(cq, "✅ Объявил." if _in_dm(sec) else "✅ Объявил в группе.")


def _tell(chat_id: int, text: str, **kw) -> bool:
    try:
        tg.send(chat_id, text, **kw)
        return True
    except tg.TelegramError as e:
        log.warning("Сообщение %s: %s", chat_id, e)
        return False


def _approve_guardian(cq: dict, sec, payload: dict, coach_id: int) -> None:
    """✅ тренера на второго родителя: привязка + «✓ Привязал…» и запрос телефона человеку."""
    user = payload["user"]
    kid = db.one("SELECT id, name FROM members WHERE id = ? AND section_id = ?", (payload["member_id"], sec["id"]))
    if kid is None:
        _append_to_message(cq, "Ребёнка больше нет в секции — не привязал.")
        return
    inv = {"code": payload["code"], "member_id": kid["id"], "kid": kid["name"], "section_id": sec["id"],
           "title": sec["title"]}
    onboarding.link(inv, user, coach_id)
    if _tell(user["id"], onboarding.linked_text(inv)) and not onboarding._has_phone(user["id"]):
        _tell(user["id"], onboarding.PHONE_TEXT, markup=onboarding.PHONE_KEYBOARD)
    _append_to_message(cq, "✅ Привязал.")


def _in_dm(sec) -> bool:
    """Демо-секция (/demo): чат секции — личка тренера, «в группу» там не к месту."""
    return sec["chat_id"] == sec["owner_tg_id"]


def _append_to_message(cq: dict, line: str) -> None:
    msg = cq.get("message") or {}
    if not msg.get("message_id"):
        return
    try:
        tg.edit(msg["chat"]["id"], msg["message_id"], f"{msg.get('text', '')}\n\n{line}")
    except tg.TelegramError as e:
        log.warning("edit: %s", e)
