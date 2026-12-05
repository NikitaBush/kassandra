"""Расчёт месяца — только Python (DECISIONS.md, раздел 3) — и жизненный цикл счёта: draft → ✅ → approved.

1. Занятия ребёнка = дни месяца, где день недели ∈ (дни ребёнка ∩ расписание секции), минус отмены.
2. Пропуск засчитан, если день ∈ занятия И coach_status ≠ 'present' И
   ((warned И skip_warned = 1) ИЛИ (не warned И counted = 1 — решение тренера)).
3. amount = (занятия − засчитанные) × цена (своя у ребёнка или секции).
4. monthly (абонемент): amount = цена месяца, пропуски не вычитаются.
5. Проверки: 0 ≤ засчитанные ≤ занятия; 0 ≤ amount ≤ занятия × цена. Вне границ — строку не создаём.

После approved строки счёта не меняются (это же стережёт триггер в schema.sql).
"""
import calendar
import hashlib
import html
import json
import re
from datetime import date

import db
import fmt
import section

MONTH_RE = re.compile(r"^(20\d\d)-(0[1-9]|1[0-2])$")


class BillError(Exception):
    pass


def parse_month(text: str) -> str:
    m = MONTH_RE.match(text.strip())
    if not m:
        raise BillError("Месяц — в формате ГГГГ-ММ, например /bill 2026-12")
    return text.strip()


def month_days(month: str) -> list[date]:
    y, m = int(month[:4]), int(month[5:7])
    return [date(y, m, d) for d in range(1, calendar.monthrange(y, m)[1] + 1)]


# ---------- расчёт ----------

def calc_member(days: list[date], child_days: set, schedule_days: set, cancellations: set,
                absences: list, price_kop: int, mode: str, skip_warned: int) -> dict:
    """Чистая функция: одна строка счёта. absences — строки с day/warned/counted/coach_status."""
    weekdays = child_days & schedule_days
    planned = [d for d in days if d.weekday() in weekdays]
    sessions = [d for d in planned if d.isoformat() not in cancellations]
    session_set = {d.isoformat() for d in sessions}
    skips, not_counted = [], []
    for a in sorted(absences, key=lambda r: r["day"]):
        if a["day"] not in session_set:
            continue                                   # не его день, отменено или другой месяц
        if mode == "monthly":
            not_counted.append({"day": a["day"], "why": "абонемент"})
        elif a["coach_status"] == "present":
            not_counted.append({"day": a["day"], "why": "тренер отметил: был"})
        elif a["warned"]:
            if skip_warned == 1:
                skips.append({"day": a["day"], "warned": True})
            else:
                not_counted.append({"day": a["day"], "why": "правило секции: не вычитаем"})
        elif a["counted"] == 1:
            skips.append({"day": a["day"], "warned": False})
        else:
            why = "тренер не засчитал" if a["counted"] == 0 else "без предупреждения"
            not_counted.append({"day": a["day"], "why": why})
    n_sessions, n_skips = len(sessions), len(skips)
    amount = price_kop if mode == "monthly" else (n_sessions - n_skips) * price_kop
    return {
        "sessions": n_sessions, "skips": n_skips, "price_kop": price_kop, "amount_kop": amount,
        "breakdown": {
            "mode": mode,
            "price_kop": price_kop,
            "weekdays": sorted(weekdays),
            "sessions": sorted(session_set),
            "skips": skips,
            "not_counted": not_counted,
            "cancellations": [d.isoformat() for d in planned if d.isoformat() in cancellations],
        },
    }


def check_line(line: dict, mode: str) -> str | None:
    """Проверки раздела 3.5. → текст проблемы или None."""
    s, k, price, amount = line["sessions"], line["skips"], line["price_kop"], line["amount_kop"]
    if not 0 <= k <= s:
        return f"пропусков {k} при {s} занятиях"
    if price < 0:
        return f"цена {price} коп. меньше нуля"
    if mode == "monthly":
        if amount != price:
            return f"сумма {amount} коп. не равна цене абонемента {price} коп."
    elif not 0 <= amount <= s * price:
        return f"сумма {amount} коп. вне границ 0…{s * price} коп."
    return None


def calc_month(section_id: int, month: str) -> tuple[list, list]:
    """→ (строки счёта, проблемы). Строка с проблемой в счёт не попадает."""
    month = parse_month(month)
    sec = db.one("SELECT * FROM sections WHERE id = ?", (section_id,))
    if sec is None:
        raise BillError(f"Секция {section_id} не найдена")
    schedule_days = set(section.schedule(section_id))
    days = month_days(month)
    cancellations = {r["day"] for r in db.q(
        "SELECT day FROM cancellations WHERE section_id = ? AND day LIKE ?", (section_id, month + "-%"))}
    lines, problems = [], []
    for m in section.members(section_id):
        absences = db.q("SELECT day, warned, counted, coach_status FROM absences WHERE member_id = ? AND day LIKE ?",
                        (m["id"], month + "-%"))
        price = m["price_kop"] if m["price_kop"] is not None else sec["price_kop"]
        line = calc_member(days, set(section.member_days(m["id"])), schedule_days, cancellations,
                           absences, price, sec["billing_mode"], sec["skip_warned"])
        line.update(member_id=m["id"], name=m["name"])
        problem = check_line(line, sec["billing_mode"])
        if problem:
            problems.append(f"{m['name']}: {problem}")
        else:
            lines.append(line)
    return lines, problems


# ---------- счёт: черновик, пересчёт, ✅ ----------

def get_bill(bill_id: int):
    return db.one("SELECT * FROM bills WHERE id = ?", (bill_id,))


def bill_lines(bill_id: int):
    return db.q("SELECT bl.*, m.name FROM bill_lines bl JOIN members m ON m.id = bl.member_id "
                "WHERE bl.bill_id = ? ORDER BY m.id", (bill_id,))


def bill_total(bill_id: int) -> int:
    return db.one("SELECT COALESCE(SUM(amount_kop), 0) s FROM bill_lines WHERE bill_id = ?", (bill_id,))["s"]


def bill_version(bill_id: int) -> str:
    """Отпечаток строк: ✅ подтверждает ровно ту таблицу, которую тренер видел."""
    rows = [(r["member_id"], r["sessions"], r["skips"], r["price_kop"], r["amount_kop"]) for r in bill_lines(bill_id)]
    return hashlib.sha1(json.dumps(rows).encode()).hexdigest()[:8]


def _write_lines(bill, actor_tg_id, lines, problems) -> None:
    db.run("DELETE FROM bill_lines WHERE bill_id = ?", (bill["id"],))
    for ln in lines:
        db.run("INSERT INTO bill_lines (bill_id, member_id, sessions, skips, price_kop, amount_kop, breakdown) "
               "VALUES (?, ?, ?, ?, ?, ?, ?)",
               (bill["id"], ln["member_id"], ln["sessions"], ln["skips"], ln["price_kop"], ln["amount_kop"],
                json.dumps(ln["breakdown"], ensure_ascii=False)))
    db.audit("bill_calculated", bill["section_id"], actor_tg_id, {
        "bill_id": bill["id"], "month": bill["month"], "lines": len(lines),
        "total_kop": sum(ln["amount_kop"] for ln in lines), "problems": problems})


def prepare_bill(section_id: int, month: str, actor_tg_id: int):
    """/bill: черновик создаётся или пересчитывается; утверждённый — только показывается.
    → (bill, frozen, problems)."""
    month = parse_month(month)
    with db.transaction():
        bill = db.one("SELECT * FROM bills WHERE section_id = ? AND month = ?", (section_id, month))
        if bill is not None and bill["status"] != "draft":
            return bill, True, []
        lines, problems = calc_month(section_id, month)
        if bill is None:
            bill_id = db.run("INSERT INTO bills (section_id, month) VALUES (?, ?)", (section_id, month))
            bill = get_bill(bill_id)
        _write_lines(bill, actor_tg_id, lines, problems)
    return bill, False, problems


def recalc(bill_id: int, actor_tg_id: int) -> str:
    """✏️ «Пересчитать». → 'recalculated' | 'frozen' | 'forbidden'."""
    with db.transaction():
        bill = get_bill(bill_id)
        if not _is_owner(bill, actor_tg_id):
            return "forbidden"
        if bill["status"] != "draft":
            return "frozen"
        lines, problems = calc_month(bill["section_id"], bill["month"])
        _write_lines(bill, actor_tg_id, lines, problems)
    return "recalculated"


def approve(bill_id: int, actor_tg_id: int, version: str) -> str:
    """✅ «Отправить родителям». → 'approved' | 'already' | 'changed' | 'forbidden'."""
    with db.transaction():
        bill = get_bill(bill_id)
        if not _is_owner(bill, actor_tg_id):
            return "forbidden"
        if bill["status"] != "draft":
            return "already"
        if bill_version(bill_id) != version:
            return "changed"
        db.run("UPDATE bills SET status = 'approved', approved_by = ?, approved_at = datetime('now') "
               "WHERE id = ? AND status = 'draft'", (actor_tg_id, bill_id))
        db.audit("bill_approved", bill["section_id"], actor_tg_id,
                 {"bill_id": bill_id, "month": bill["month"], "total_kop": bill_total(bill_id), "version": version})
    return "approved"


def _is_owner(bill, tg_id: int) -> bool:
    if bill is None:
        return False
    sec = db.one("SELECT owner_tg_id FROM sections WHERE id = ?", (bill["section_id"],))
    return sec is not None and sec["owner_tg_id"] == tg_id


# ---------- таблица для тренера ----------

STATUS_TITLES = {"draft": "черновик", "approved": "утверждён ✅", "sent": "отправлен родителям ✅"}


def _day(iso: str) -> str:
    return fmt.day_short(date.fromisoformat(iso))


def line_text(r) -> str:
    """Расшифровка строки счёта одной фразой (для тренера и родителя). r — строка bill_lines + name."""
    b = json.loads(r["breakdown"] or "{}")
    price = fmt.rub(r["price_kop"])
    days_text = fmt.days_str(b.get("weekdays", []))
    if b.get("mode") == "monthly":
        text = f"{r['name']}: абонемент {price} ({r['sessions']} зан., {days_text})"
    else:
        text = f"{r['name']}: {r['sessions']} зан. ({days_text})"
        if b.get("skips"):
            text += " − пропуск " + ", ".join(
                _day(s["day"]) + ("" if s["warned"] else " (засчитал тренер)") for s in b["skips"])
        text += f" = {r['sessions'] - r['skips']} × {price}"
    if b.get("cancellations"):
        text += "; отменено: " + ", ".join(_day(d) for d in b["cancellations"])
    if b.get("not_counted"):
        text += "; не вычтено: " + ", ".join(f"{_day(n['day'])} — {n['why']}" for n in b["not_counted"])
    return text


def render(bill_id: int, problems: list | None = None) -> str:
    """HTML для Telegram: таблица в <pre> + расшифровка по каждому ребёнку."""
    bill = get_bill(bill_id)
    sec = db.one("SELECT title, billing_mode FROM sections WHERE id = ?", (bill["section_id"],))
    rows = bill_lines(bill_id)
    esc = html.escape
    head = (f"<b>{esc(sec['title'])} · счёт за {fmt.month_title(bill['month'])}</b>\n"
            f"Статус: {STATUS_TITLES.get(bill['status'], bill['status'])}")
    if not rows:
        return head + "\n\nВ счёте нет строк — добавьте детей через /kids."

    name_w = min(max(len(r["name"]) for r in rows + [{"name": "Ребёнок"}]), 14)
    amounts = [fmt.rub(r["amount_kop"]) for r in rows]
    total = fmt.rub(bill_total(bill_id))
    amt_w = max(len(a) for a in amounts + [total, "Сумма"])
    table = [f"{'Ребёнок':<{name_w}} {'Зан':>3} {'Проп':>4} {'Сумма':>{amt_w}}"]
    for r, a in zip(rows, amounts):
        table.append(f"{r['name'][:name_w]:<{name_w}} {r['sessions']:>3} {r['skips']:>4} {a:>{amt_w}}")
    table.append(f"{'Итого':<{name_w + 9}} {total:>{amt_w}}")

    details = [esc(line_text(r)) for r in rows]

    out = f"{head}\n<pre>{esc(chr(10).join(table))}</pre>\nРасшифровка:\n" + "\n".join(details)
    if problems:
        out += "\n\n⚠️ Не включил в счёт (проверьте данные):\n" + "\n".join(esc(p) for p in problems)
    if bill["status"] == "draft":
        out += "\n\n✅ — утвердить: после этого строки не меняются. ✏️ — пересчитать с текущими данными."
    return out


def keyboard(bill_id: int) -> dict | None:
    bill = get_bill(bill_id)
    if bill["status"] != "draft":
        return None
    return {"inline_keyboard": [[
        {"text": "✅ Отправить родителям", "callback_data": f"b:{bill_id}:ok:{bill_version(bill_id)}"},
        {"text": "✏️ Пересчитать", "callback_data": f"b:{bill_id}:re"},
    ]]}
