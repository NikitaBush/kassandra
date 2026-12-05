"""Агент: замечает → предлагает тренеру → после ✅ делает (DECISIONS.md, раздел 1а). Без Telegram — его делает agent_ui.

Предложения — таблица proposals, одно на событие (UNIQUE section_id + kind + ref):
  refund  ref {"day": "2026-12-14"}            — отменили оплаченное занятие; строки refunds (proposed) создаются сразу
  remind  ref {"bill_id": 7, "date": "…"}       — есть неоплатившие; не чаще раза в сутки на счёт
  autopay ref {"bill_id": 7}                    — у кого есть включённая сохранённая карта
Решение тренера переводит proposed → done | rejected ровно один раз (повторное нажатие — «Уже обработано»).
"""
import json
import logging
from datetime import date, datetime

import billing
import db
import fmt
import mcp_client
import payments

log = logging.getLogger(__name__)

REMIND_MIN_AGE_HOURS = 24      # фоновое напоминание — не раньше чем через сутки после отправки счёта


# ---------- proposals ----------

def propose(section_id: int, kind: str, key: dict) -> tuple[int, bool]:
    """→ (id, создано_сейчас). Повтор того же события возвращает существующее предложение."""
    ref = json.dumps(key, ensure_ascii=False, sort_keys=True)
    created = db.run("INSERT OR IGNORE INTO proposals (section_id, kind, ref) VALUES (?, ?, ?)",
                     (section_id, kind, ref))
    pid = db.one("SELECT id FROM proposals WHERE section_id = ? AND kind = ? AND ref = ?",
                 (section_id, kind, ref))["id"]
    if created:
        db.audit("proposal_created", section_id, None, {"proposal_id": pid, "kind": kind, **key})
    return pid, bool(created)


def take(pid: int, status: str):
    """proposed → status ровно один раз. → строка или None, если уже решено."""
    with db.transaction():
        row = db.one("SELECT * FROM proposals WHERE id = ?", (pid,))
        if row is None or row["status"] != "proposed":
            return None
        db.run("UPDATE proposals SET status = ? WHERE id = ?", (status, pid))
    return row


def pending(section_id: int) -> list:
    return db.q("SELECT * FROM proposals WHERE section_id = ? AND status = 'proposed' ORDER BY id", (section_id,))


def key(row) -> dict:
    return json.loads(row["ref"])


# ---------- 1. возврат за отменённое оплаченное занятие ----------

def refund_reason(day: str) -> str:
    return f"Возврат за отменённое занятие {fmt.day_short(date.fromisoformat(day))}"


def session_price(line) -> int:
    """Цена одного занятия по строке счёта: per_session — цена; абонемент — доля суммы."""
    b = json.loads(line["breakdown"])
    if b.get("mode") == "monthly":
        return line["amount_kop"] // max(len(b.get("sessions") or []), 1)
    return b["price_kop"]


def overpaid_for_day(section_id: int, day: str) -> list[dict]:
    """Кто заплатил за занятие day в утверждённом счёте: оно было в счёте и не вычтено как пропуск."""
    out = []
    bills = db.q("SELECT id FROM bills WHERE section_id = ? AND month = ? AND status IN ('approved', 'sent')",
                 (section_id, day[:7]))
    for bill in bills:
        for line in billing.bill_lines(bill["id"]):
            b = json.loads(line["breakdown"])
            if day not in (b.get("sessions") or []) or day in {s["day"] for s in b.get("skips") or []}:
                continue
            pay = db.one("SELECT * FROM payments WHERE kind = 'bill' AND ref_id = ? AND member_id = ? "
                         "AND status = 'succeeded'", (bill["id"], line["member_id"]))
            if pay is None:
                continue
            out.append({"payment": pay, "name": line["name"], "member_id": line["member_id"],
                        "amount_kop": min(session_price(line), pay["paid_kop"])})
    return out


def propose_refund(section_id: int, day: str) -> tuple[int, bool] | None:
    """После ✅ отмены занятия. → (proposal_id, создано) или None, если возвращать некому."""
    candidates = [c for c in overpaid_for_day(section_id, day) if c["amount_kop"] > 0]
    if not candidates:
        return None
    pid, created = propose(section_id, "refund", {"day": day})
    if created:
        with db.transaction():
            for c in candidates:
                db.run("INSERT INTO refunds (payment_id, amount_kop, reason) VALUES (?, ?, ?)",
                       (c["payment"]["id"], c["amount_kop"], refund_reason(day)))
    return pid, created


def refund_rows(section_id: int, day: str, status: str | None = None) -> list:
    sql = ("SELECT r.*, p.yk_id, p.paid_kop, p.payer_tg_id, p.member_id, p.kind, p.ref_id, m.name FROM refunds r "
           "JOIN payments p ON p.id = r.payment_id JOIN members m ON m.id = p.member_id "
           "WHERE m.section_id = ? AND r.reason = ?")
    args = [section_id, refund_reason(day)]
    if status:
        sql += " AND r.status = ?"
        args.append(status)
    return db.q(sql + " ORDER BY p.member_id", args)


def _names(names: list[str]) -> str:
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " и " + names[-1]


def refund_text(section_id: int, day: str) -> str:
    """«Отменено Пн 14 дек. За Лёшу и Машу это занятие уже оплачено — вернуть по 500 ₽?»"""
    rows = refund_rows(section_id, day, "proposed")
    head = (f"Отменено {fmt.day_short(date.fromisoformat(day))}. "
            f"За {_names([fmt.accusative(r['name']) for r in rows])} это занятие уже оплачено — вернуть")
    if len(rows) == 1:
        return f"{head} {fmt.rub(rows[0]['amount_kop'])}?"
    if len({r["amount_kop"] for r in rows}) == 1:
        return f"{head} по {fmt.rub(rows[0]['amount_kop'])}?"
    return f"{head}: " + ", ".join(f"{r['name']} {fmt.rub(r['amount_kop'])}" for r in rows) + "?"


def execute_refund(section_id: int, day: str, actor_tg_id: int) -> list[dict]:
    """✅ тренера: по каждой строке — проверка суммы возвратов в ЮKassa → create_refund → done/failed.
    → [{name, member_id, payer_tg_id, amount_kop, ok, error}]."""
    with db.transaction():
        rows = refund_rows(section_id, day, "proposed")
        for r in rows:
            db.run("UPDATE refunds SET status = 'approved', approved_by = ? WHERE id = ? AND status = 'proposed'",
                   (actor_tg_id, r["id"]))
    client = payments._client(section_id)
    out = []
    for r in rows:
        res = {"name": r["name"], "member_id": r["member_id"], "payer_tg_id": r["payer_tg_id"],
               "bill_id": r["ref_id"] if r["kind"] == "bill" else None,
               "amount_kop": r["amount_kop"], "ok": False, "error": None}
        try:
            already = sum(x["amount_kop"] for x in client.get_refunds(r["yk_id"]) if x["status"] != "canceled")
            if already + r["amount_kop"] > r["paid_kop"]:
                raise ValueError(f"вернули бы больше оплаченного: уже возвращено {fmt.rub(already)}, "
                                 f"оплачено {fmt.rub(r['paid_kop'])}")
            phone = db.one("SELECT phone FROM guardians WHERE member_id = ? AND tg_id = ?",
                           (r["member_id"], r["payer_tg_id"]))
            receipt = mcp_client.make_receipt(r["amount_kop"], r["reason"], phone=phone["phone"] if phone else None)
            refund_id, _ = client.create_refund(r["yk_id"], r["amount_kop"], r["reason"], receipt=receipt)
            db.run("UPDATE refunds SET status = 'done', yk_refund_id = ? WHERE id = ?", (refund_id, r["id"]))
            db.audit("refund_done", section_id, actor_tg_id, {"refund_id": r["id"], "payment_id": r["payment_id"],
                                                              "amount_kop": r["amount_kop"], "yk_refund_id": refund_id})
            res["ok"] = True
        except Exception as e:
            unknown = isinstance(e, mcp_client.McpUnknownOutcome)
            db.run("UPDATE refunds SET status = 'failed' WHERE id = ?", (r["id"],))
            db.audit("refund_unknown" if unknown else "refund_failed", section_id, actor_tg_id,
                     {"refund_id": r["id"], "error": str(e)})
            log.error("refund %s: %s", r["id"], e)
            res["error"] = ("ЮKassa не ответила — проверьте в кабинете, повторно не возвращаю" if unknown
                            else mcp_client.short_error(e))
        out.append(res)
    return out


def reject_refund(section_id: int, day: str, actor_tg_id: int) -> None:
    for r in refund_rows(section_id, day, "proposed"):
        db.run("UPDATE refunds SET status = 'rejected', approved_by = ? WHERE id = ? AND status = 'proposed'",
               (actor_tg_id, r["id"]))


# ---------- 2. напоминание неоплатившим ----------

def unpaid(bill_id: int) -> list[dict]:
    return [r for r in payments.bill_status(bill_id)
            if r["amount_kop"] > 0 and (r["payment"] is None or r["payment"]["status"] != "succeeded")
            and not (r["payment"] is not None and r["payment"]["autopay"])]


def _sent_at(bill_id: int) -> datetime | None:
    row = db.one("SELECT at FROM audit_log WHERE action = 'bill_sent' AND json_extract(details, '$.bill_id') = ? "
                 "ORDER BY id LIMIT 1", (bill_id,))
    return datetime.fromisoformat(row["at"]) if row else None


def propose_reminders(section_id: int, manual: bool, now: datetime | None = None) -> list[tuple[int, bool]]:
    """Отправленные счета с неоплатившими → предложение «Напомнить?» (ключ — счёт + дата: одно в сутки).
    Фон: не раньше суток после отправки счёта и пока не решено предыдущее. /agent (manual) — сразу."""
    now = now or datetime.utcnow()
    out = []
    for bill in db.q("SELECT * FROM bills WHERE section_id = ? AND status = 'sent' ORDER BY month", (section_id,)):
        if not unpaid(bill["id"]):
            continue
        if not manual:
            if any(p["kind"] == "remind" and key(p)["bill_id"] == bill["id"] for p in pending(section_id)):
                continue
            sent = _sent_at(bill["id"])
            if sent is None or (now - sent).total_seconds() < REMIND_MIN_AGE_HOURS * 3600:
                continue
        out.append(propose(section_id, "remind", {"bill_id": bill["id"], "date": now.date().isoformat()}))
    return out


def reminded_recently(bill_id: int, now: datetime | None = None) -> bool:
    """Напоминание по счёту уже рассылали за последние сутки — второй раз не шлём."""
    now = now or datetime.utcnow()
    row = db.one("SELECT at FROM audit_log WHERE action = 'reminders_sent' AND json_extract(details, '$.bill_id') = ? "
                 "ORDER BY id DESC LIMIT 1", (bill_id,))
    return row is not None and (now - datetime.fromisoformat(row["at"])).total_seconds() < 24 * 3600


def remind_text(bill_id: int) -> str:
    rows = unpaid(bill_id)
    bill = billing.get_bill(bill_id)
    due = [r for r in payments.bill_status(bill_id) if r["amount_kop"] > 0]
    month = fmt.MONTHS[int(bill["month"][5:7]) - 1]
    if not rows:
        return f"Счёт за {month}: все оплатили."
    amounts = {r["amount_kop"] for r in rows}
    names = ", ".join(r["name"] for r in rows)
    if len(amounts) == 1:
        tail = f"{fmt.rub(rows[0]['amount_kop'])}" + (" каждый" if len(rows) > 1 else "")
        return f"Счёт за {month}: не оплатили {len(rows)} из {len(due)} ({names}), {tail}. Напомнить?"
    detail = ", ".join(f"{r['name']} {fmt.rub(r['amount_kop'])}" for r in rows)
    return f"Счёт за {month}: не оплатили {len(rows)} из {len(due)} ({detail}). Напомнить?"


# ---------- 3. автоплатёж ----------

def autopay_text(bill_id: int) -> str:
    rows = payments.autopay_candidates(bill_id)
    items = ", ".join(f"{r['name']} {fmt.rub(r['amount_kop'])}" for r in rows)
    return f"Списать автоплатежом с сохранённых карт: {items}?"


def autopay_pending_members(bill_id: int) -> set:
    """Дети, по которым ждём решения тренера об автоплатеже — им ссылку пока не создаём."""
    bill = billing.get_bill(bill_id)
    row = db.one("SELECT status FROM proposals WHERE section_id = ? AND kind = 'autopay' AND ref = ?",
                 (bill["section_id"], json.dumps({"bill_id": bill_id})))
    if row is not None and row["status"] != "proposed":
        return set()
    return {r["member_id"] for r in payments.autopay_candidates(bill_id)}


# ---------- для /agent ----------

def describe(row) -> str:
    """Текст предложения из текущих данных."""
    k = key(row)
    if row["kind"] == "refund":
        if not refund_rows(row["section_id"], k["day"], "proposed"):
            return f"Возврат за {k['day']}: возвращать некому."
        return refund_text(row["section_id"], k["day"])
    if row["kind"] == "remind":
        return remind_text(k["bill_id"])
    if row["kind"] == "autopay":
        return autopay_text(k["bill_id"])
    if row["kind"] == "absence":
        return "Пропуск ждёт вашего подтверждения: " + ", ".join(f"{d}" for _, d, _ in k.get("records", []))
    if row["kind"] == "guardian":
        return k.get("text", "Новый родитель ждёт подтверждения")
    if row["kind"] == "cancel":
        return "Отмена занятия ждёт подтверждения: " + ", ".join(k.get("cancel_days", []))
    if row["kind"] == "collection":
        c = db.one("SELECT * FROM collections WHERE id = ?", (k.get("collection_id"),))
        return f"Сбор «{c['title']}» {fmt.rub(c['amount_kop'])} ждёт подтверждения" if c else "Сбор ждёт подтверждения"
    return row["kind"]
