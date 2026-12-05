"""/report — итоги месяца по секции. Только чтение из БД: без MCP и без LLM.

Суммы — из существующих функций: billing.bill_total, payments.bill_status, payments.refunded_kop.
"""
from datetime import date, datetime

import billing
import db
import fmt
import payments

MONTHS_GEN = ["января", "февраля", "марта", "апреля", "мая", "июня",
              "июля", "августа", "сентября", "октября", "ноября", "декабря"]
SEND_DAY, SEND_HOUR = 1, 10          # автоотправка: 1-го числа с 10:00 (часы сервера)


def issued_bill(section_id: int, month: str):
    """Утверждённый или разосланный счёт за месяц (черновик — ещё не выставлен)."""
    bill = payments.bill_for_month(section_id, month)
    return bill if bill is not None and bill["status"] in ("approved", "sent") else None


def _month_gen(month: str, current_year: int) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return MONTHS_GEN[m - 1] if y == current_year else f"{MONTHS_GEN[m - 1]} {y}"


def month_text(section_id: int, month: str, today: date | None = None) -> str:
    today = today or date.today()
    sec = db.one("SELECT title FROM sections WHERE id = ?", (section_id,))
    bill = issued_bill(section_id, month)
    if bill is None:
        return f"Счёт за {fmt.month_title(month, today.year)} ещё не выставлен — /bill {month}"

    rows = [r for r in payments.bill_status(bill["id"]) if r["amount_kop"] > 0]
    paid = [r for r in rows if r["payment"] is not None and r["payment"]["status"] == "succeeded"]
    unpaid = [r for r in rows if r not in paid]
    refunds = [payments.refunded_kop(r["payment"]["id"]) for r in paid]
    refunds = [x for x in refunds if x]
    collected = sum(r["payment"]["paid_kop"] for r in paid)
    autopaid = sum(r["payment"]["paid_kop"] for r in paid if r["payment"]["autopay"])

    first, last = billing.month_days(month)[0].isoformat(), billing.month_days(month)[-1].isoformat()
    skips = db.q("SELECT m.name, a.day FROM absences a JOIN members m ON m.id = a.member_id "
                 "WHERE m.section_id = ? AND a.day BETWEEN ? AND ? AND COALESCE(a.coach_status, '') <> 'present' "
                 "ORDER BY a.day, m.id", (section_id, first, last))
    cancels = db.q("SELECT day FROM cancellations WHERE section_id = ? AND day BETWEEN ? AND ? ORDER BY day",
                   (section_id, first, last))

    def day(iso: str) -> str:
        return fmt.day_short(date.fromisoformat(iso))

    skip_text = str(len(skips))
    if skips:
        skip_text += " (" + ", ".join(f"{s['name']} {day(s['day'])}" for s in skips) + ")"
    lines = [
        f"📊 {sec['title']} — итоги {_month_gen(month, today.year)}",
        f"Начислено: {fmt.rub(billing.bill_total(bill['id']))} · собрано: {fmt.rub(collected)} "
        f"({len(paid)} из {len(rows)})",
        f"Возвраты: {fmt.rub(sum(refunds))} ({len(refunds)})" if refunds else "Возвраты: нет",
        ("Не оплатили: " + ", ".join(f"{r['name']} {fmt.rub(r['amount_kop'])}" for r in unpaid))
        if unpaid else "Не оплатили: никто — все оплатили ✅",
        f"Пропуски: {skip_text} · отмены: " + (", ".join(day(c["day"]) for c in cancels) if cancels else "нет"),
        f"Автоплатежом: {fmt.rub(autopaid)}",
    ]
    return "\n".join(lines)


def previous_month(today: date) -> str:
    first = today.replace(day=1)
    y, m = (first.year - 1, 12) if first.month == 1 else (first.year, first.month - 1)
    return f"{y}-{m:02d}"


def _sent_key(section_id: int, month: str) -> str:
    return f"month_report:{section_id}:{month}"


def due_reports(now: datetime) -> list[tuple]:
    """1-го числа с 10:00: секции, где за прошлый месяц был счёт и итоги ещё не отправлены → [(sec, month)]."""
    if now.day != SEND_DAY or now.hour < SEND_HOUR:
        return []
    month = previous_month(now.date())
    return [(sec, month) for sec in db.q("SELECT * FROM sections ORDER BY id")
            if issued_bill(sec["id"], month) is not None and db.kv_get(_sent_key(sec["id"], month)) is None]


def mark_sent(section_id: int, month: str) -> None:
    db.kv_set(_sent_key(section_id, month), datetime.now().isoformat(timespec="seconds"))
    db.audit("month_report_sent", section_id, None, {"month": month})
