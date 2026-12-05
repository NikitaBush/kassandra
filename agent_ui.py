"""Агент в Telegram: предложения тренеру с кнопками ✅/✏️, исполнение после ✅, фон раз в час, /agent.

Логика — в agent.py. callback_data: 'a:<proposal_id>:y|n'.
"""
import logging
import threading
from datetime import date, datetime

import agent
import billing
import callbacks
import db
import fmt
import mcp_client
import payments
import payments_ui
import report
import tg

log = logging.getLogger(__name__)

SCAN_EVERY = 3600
QUIET_HOURS = (21, 9)          # фоновые предложения тренеру — не ночью (по часам сервера)
BUTTONS = {"refund": "✅ Вернуть", "remind": "✅ Напомнить", "autopay": "✅ Списать"}
_scanner: threading.Thread | None = None
_stop = threading.Event()


def _markup(row) -> dict:
    prefix = "a" if row["kind"] in BUTTONS else "k"          # absence/cancel/collection решает actions.py
    yes = BUTTONS.get(row["kind"], "✅ Да")
    return {"inline_keyboard": [[{"text": yes, "callback_data": f"{prefix}:{row['id']}:y"},
                                 {"text": "✏️ Нет", "callback_data": f"{prefix}:{row['id']}:n"}]]}


def send_proposal(pid: int) -> bool:
    row = db.one("SELECT * FROM proposals WHERE id = ?", (pid,))
    sec = db.one("SELECT * FROM sections WHERE id = ?", (row["section_id"],))
    try:
        tg.send(sec["owner_tg_id"], "🤖 " + agent.describe(row), markup=_markup(row))
        return True
    except tg.TelegramError as e:
        log.warning("Предложение %s тренеру: %s", pid, e)
        return False


# ---------- события ----------

def after_cancel(section_id: int, days: list[str]) -> None:
    """Тренер ✅ подтвердил отмену: если занятие уже оплачено — предложить возврат (по предложению на день)."""
    for day in days:
        res = agent.propose_refund(section_id, day)
        if res is not None and res[1]:
            send_proposal(res[0])


# ---------- решение тренера ----------

@callbacks.on("a")
def on_decision(cq: dict, rest: str) -> None:
    pid_s, _, answer = rest.partition(":")
    row = db.one("SELECT * FROM proposals WHERE id = ?", (int(pid_s),))
    if row is None:
        tg.answer_callback(cq["id"], "Предложение устарело")
        return
    sec = db.one("SELECT * FROM sections WHERE id = ?", (row["section_id"],))
    coach_id = cq["from"]["id"]
    if coach_id != sec["owner_tg_id"]:
        tg.answer_callback(cq["id"], "Решает только тренер секции", alert=True)
        return
    approve = answer == "y"
    if agent.take(row["id"], "done" if approve else "rejected") is None:
        tg.answer_callback(cq["id"], "Уже обработано")
        return
    db.audit("proposal_approved" if approve else "proposal_rejected", sec["id"], coach_id,
             {"proposal_id": row["id"], "kind": row["kind"], **agent.key(row)})
    tg.answer_callback(cq["id"], "Делаю" if approve else "Хорошо, не делаю")
    # MCP отвечает секундами — polling Telegram не ждёт.
    threading.Thread(target=_execute, args=(row, sec, coach_id, approve, cq), daemon=True,
                     name=f"proposal-{row['id']}").start()


def _execute(row, sec, coach_id: int, approve: bool, cq: dict) -> None:
    try:
        line = EXECUTORS[row["kind"]](row, sec, coach_id, approve)
    except Exception as e:
        log.exception("Предложение %s", row["id"])
        line = f"⚠️ Не получилось: {mcp_client.short_error(e)}"
    _append(cq, line)


def _refund(row, sec, coach_id: int, approve: bool) -> str:
    day = agent.key(row)["day"]
    if not approve:
        agent.reject_refund(sec["id"], day, coach_id)
        return "✏️ Не возвращаю."
    results = agent.execute_refund(sec["id"], day, coach_id)
    day_text = fmt.day_short(date.fromisoformat(day))
    ok, failed = [r for r in results if r["ok"]], [r for r in results if not r["ok"]]
    for r in ok:
        payments_ui._dm(r["payer_tg_id"], f"↩️ Вернули {fmt.rub(r['amount_kop'])} за отменённое {day_text} "
                                          f"({r['name']}), деньги придут на карту.")
    for bill_id in {r["bill_id"] for r in ok if r["bill_id"]}:
        payments_ui.post_report(bill_id)                # отчёт правится на месте: «Маша — 6 000 ₽ (возврат 500 ₽)»
    parts = []
    if ok:
        parts.append("✅ Вернул: " + ", ".join(f"{r['name']} {fmt.rub(r['amount_kop'])}" for r in ok))
    if failed:
        parts.append("⚠️ Не вернул: " + "; ".join(f"{r['name']} — {r['error']}" for r in failed))
    return "\n".join(parts) or "Возвращать некому."


def _remind(row, sec, coach_id: int, approve: bool) -> str:
    bill_id = agent.key(row)["bill_id"]
    if not approve:
        return "✏️ Не напоминаю."
    if agent.reminded_recently(bill_id):
        return "Сегодня уже напоминал — следующий раз не раньше чем через сутки."
    bill = billing.get_bill(bill_id)
    rows = agent.unpaid(bill_id)
    if not rows:
        return "Все уже оплатили — напоминать некому."
    month = payments_ui._month(bill)
    by_parent, problems = {}, []
    for r in rows:
        link = payments.ensure_link(bill_id, r["member_id"])
        if link.payment is None:
            problems.append(link.text)
            continue
        r["payment"] = link.payment
        for g in payments.guardians(r["member_id"]):
            by_parent.setdefault(g["tg_id"], []).append(r)
    sent = 0
    for tg_id, kids in by_parent.items():
        text, markup, _ = payments_ui.parent_message(
            bill, kids, f"Здравствуйте! Мягко напоминаю про оплату «{sec['title']}» за {month}:")
        if payments_ui._dm(tg_id, text + "\n\nЕсли уже оплатили — спасибо, просто не обращайте внимания.", markup):
            sent += 1
    db.audit("reminders_sent", sec["id"], coach_id, {"bill_id": bill_id, "parents": sent,
                                                     "members": [r["member_id"] for r in rows]})
    out = f"✅ Напомнил {sent} родител{'ю' if sent == 1 else 'ям'}."
    if problems:
        out += "\n⚠️ Не смог: " + "; ".join(problems)
    return out


def _autopay(row, sec, coach_id: int, approve: bool) -> str:
    bill_id = agent.key(row)["bill_id"]
    bill = billing.get_bill(bill_id)
    candidates = payments.autopay_candidates(bill_id)
    if not approve:
        members = {c["member_id"] for c in candidates}
        for m in members:
            payments.ensure_link(bill_id, m)
        payments_ui.send_to_parents(bill_id, members)
        payments_ui.post_report(bill_id)
        return "✏️ Не списываю — отправил родителям обычные ссылки."
    ok, failed, unknown = [], [], []
    for c in candidates:
        link = payments.charge_saved(bill_id, c["member_id"], coach_id)
        if link.payment is not None:
            ok.append(c["name"])
        elif link.error == "unknown":
            unknown.append(link.text)                   # ссылку не шлём: деньги могли уже списаться
        else:
            failed.append(c["name"])
            payments_ui.autopay_fallback(bill_id, c["member_id"], link.text.split(" — ", 1)[-1])
    payments_ui.post_report(bill_id)
    out = (f"✅ Списываю за {payments_ui._month(bill)}: {', '.join(ok)} — подтверждение ЮKassa придёт само, "
           f"родителям напишу." if ok else "" if failed or unknown else "Списывать некому.")
    if failed:
        out += f"\n⚠️ Не вышло: {', '.join(failed)} — отправил им обычные ссылки."
    if unknown:
        out += "\n❓ " + "\n❓ ".join(unknown)
    return out.strip()


EXECUTORS = {"refund": _refund, "remind": _remind, "autopay": _autopay}


def _append(cq: dict, line: str) -> None:
    msg = cq.get("message") or {}
    if not msg.get("message_id"):
        tg.send(cq["from"]["id"], line)
        return
    try:
        tg.edit(msg["chat"]["id"], msg["message_id"], f"{msg.get('text', '')}\n\n{line}")
    except tg.TelegramError as e:
        log.warning("edit предложения: %s", e)
        tg.send(cq["from"]["id"], line)


# ---------- /agent ----------

def agent_command(sec) -> int:
    """Проверить напоминания сейчас и прислать тренеру все нерешённые предложения. → сколько."""
    agent.propose_reminders(sec["id"], manual=True)
    rows = agent.pending(sec["id"])
    if not rows:
        tg.send(sec["owner_tg_id"], f"🤖 «{sec['title']}»: новых предложений нет.")
        return 0
    tg.send(sec["owner_tg_id"], f"🤖 «{sec['title']}»: ждут вашего решения — {len(rows)}.")
    for r in rows:
        send_proposal(r["id"])
    return len(rows)


# ---------- фон раз в час ----------

def scan_once(now: datetime | None = None) -> int:
    """Фоновая проверка: новые предложения «Напомнить?». → сколько отправлено."""
    n = 0
    for sec in db.q("SELECT * FROM sections ORDER BY id"):
        for pid, created in agent.propose_reminders(sec["id"], manual=False, now=now):
            if created and send_proposal(pid):
                n += 1
    send_month_reports(now)
    return n


def send_month_reports(now: datetime | None = None) -> int:
    """1-го числа с 10:00 — итоги прошлого месяца каждому тренеру, один раз (отметка в kv). → сколько."""
    now = now or datetime.now()
    n = 0
    for sec, month in report.due_reports(now):
        try:
            tg.send(sec["owner_tg_id"], report.month_text(sec["id"], month, now.date()))
        except tg.TelegramError as e:
            log.warning("Итоги месяца: секция %s: %s", sec["id"], e)      # не отмечаем — попробуем через час
            continue
        report.mark_sent(sec["id"], month)
        n += 1
    return n


def start_scanner() -> None:
    global _scanner
    if _scanner is not None and _scanner.is_alive():
        return
    _stop.clear()
    _scanner = threading.Thread(target=_scan_loop, daemon=True, name="agent-scanner")
    _scanner.start()
    log.info("Агент: проверка раз в %d мин", SCAN_EVERY // 60)


def _scan_loop() -> None:
    delay = 60                         # первая проверка — через минуту после старта, дальше раз в час
    while not _stop.wait(delay):
        delay = SCAN_EVERY
        hour = datetime.now().hour
        if QUIET_HOURS[1] <= hour < QUIET_HOURS[0]:
            try:
                scan_once()
            except Exception:
                log.exception("Агент: фоновая проверка")
