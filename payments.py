"""Платежи по счёту: ссылки ЮKassa через MCP, опрос статусов, отчёт. Без Telegram — его делает payments_ui.

Защита от дублей (у MCP нет идемпотентности):
  1) сначала INSERT в payments (pending, yk_id NULL) — уникальный индекс one_active_payment
     не даст второй активной строки на (kind, ref_id, member_id);
  2) потом create_payment;
  3) потом UPDATE yk_id, url. Упал create_payment — строку удаляем, при следующем запросе будет новая.
Повторное нажатие / вопрос родителя отдаёт ту же ссылку. canceled → при следующем запросе новая ссылка.
"""
import json
import logging
import sqlite3
from dataclasses import dataclass

import billing
import db
import fmt
import mcp_client

log = logging.getLogger(__name__)

ACTIVE = ("pending", "waiting_for_capture", "succeeded")
STALE_MINUTES = 2   # строка без yk_id старше этого — след упавшего процесса, её можно убрать


def _client(section_id: int):
    """MCP-клиент секции (свой магазин и токен). В тестах подменяется."""
    return mcp_client.for_section(section_id)


# ---------- кто платит ----------

def guardians(member_id: int):
    return db.q("SELECT * FROM guardians WHERE member_id = ? ORDER BY linked_at, tg_id", (member_id,))


def payer_for(member_id: int):
    """Родитель с телефоном (для чека 54-ФЗ) — первый привязанный."""
    return next((g for g in guardians(member_id) if g["phone"]), None)


# ---------- ссылка на оплату строки счёта ----------

@dataclass
class Link:
    payment: object = None      # строка payments (активная) или None
    error: str | None = None    # nothing | no_parent | no_phone | creating | failed
    text: str = ""              # пояснение для человека
    created: bool = False       # создана сейчас (а не взята существующая)


def active_payment(kind: str, ref_id: int, member_id: int):
    return db.one("SELECT * FROM payments WHERE kind = ? AND ref_id = ? AND member_id = ? AND status <> 'canceled'",
                  (kind, ref_id, member_id))


def description(sec_title: str, month: str, child: str) -> str:
    return f"{sec_title} · {fmt.MONTHS[int(month[5:7]) - 1]} · {child}"[:128]


def ensure_link(bill_id: int, member_id: int) -> Link:
    """Активный платёж по строке счёта: существующий или новый. Безопасно вызывать сколько угодно раз."""
    bill = billing.get_bill(bill_id)
    sec = db.one("SELECT * FROM sections WHERE id = ?", (bill["section_id"],))
    line = db.one("SELECT bl.*, m.name FROM bill_lines bl JOIN members m ON m.id = bl.member_id "
                  "WHERE bl.bill_id = ? AND bl.member_id = ?", (bill_id, member_id))
    if line is None or bill["status"] not in ("approved", "sent"):
        return Link(error="nothing", text="счёт не утверждён")
    if line["amount_kop"] <= 0:
        return Link(error="nothing", text=f"{line['name']}: 0 ₽ — платить не нужно")
    with db.transaction():
        db.run("DELETE FROM payments WHERE kind = 'bill' AND ref_id = ? AND member_id = ? AND yk_id IS NULL "
               "AND status = 'pending' AND autopay = 0 AND created_at < datetime('now', ?)",
               (bill_id, member_id, f"-{STALE_MINUTES} minutes"))
        existing = active_payment("bill", bill_id, member_id)
        if existing is not None:
            if existing["url"] or existing["status"] == "succeeded" or existing["autopay"]:
                return Link(payment=existing)
            return Link(error="creating", text=f"{line['name']}: ссылка создаётся, повторите через минуту")
        payer = payer_for(member_id)
        if payer is None:
            if not guardians(member_id):
                return Link(error="no_parent", text=f"{line['name']}: родитель не привязан — "
                                                    f"отправьте приглашение (/invite)")
            return Link(error="no_phone", text=f"{line['name']}: нет телефона родителя для чека — попросил "
                                               f"родителя поделиться номером")
        try:
            pid = db.run("INSERT INTO payments (kind, ref_id, member_id, payer_tg_id, amount_kop) "
                         "VALUES ('bill', ?, ?, ?, ?)", (bill_id, member_id, payer["tg_id"], line["amount_kop"]))
        except sqlite3.IntegrityError:      # кто-то успел раньше — ниже отдадим его строку
            pid = None
    if pid is None:
        existing = active_payment("bill", bill_id, member_id)
        if existing is not None and (existing["url"] or existing["status"] == "succeeded" or existing["autopay"]):
            return Link(payment=existing)
        return Link(error="creating", text=f"{line['name']}: ссылка создаётся, повторите через минуту")

    desc = description(sec["title"], bill["month"], line["name"])
    receipt = mcp_client.make_receipt(line["amount_kop"], desc, phone=payer["phone"])
    save = None if autopay_opted_out(member_id, payer["tg_id"]) else "required"
    try:
        yk_id, status, url = _client(sec["id"]).create_payment(
            line["amount_kop"], desc, receipt=receipt, save_payment_method=save)
        if not url:
            raise mcp_client.McpError("ЮKassa не вернула ссылку на оплату")
    except Exception as e:
        db.run("DELETE FROM payments WHERE id = ?", (pid,))
        db.audit("payment_failed", sec["id"], None, {"bill_id": bill_id, "member_id": member_id, "error": str(e)})
        log.error("create_payment %s: %s", desc, e)
        return Link(error="failed", text=f"{line['name']}: ЮKassa не создала платёж — {mcp_client.short_error(e)}")
    # Статус ведёт поллер: даже мгновенный succeeded он увидит как переход и разошлёт уведомления.
    status = "waiting_for_capture" if status == "waiting_for_capture" else "pending"
    db.run("UPDATE payments SET yk_id = ?, url = ?, status = ?, save_requested = ?, updated_at = datetime('now') "
           "WHERE id = ?", (yk_id, url, status, int(save == "required"), pid))
    db.audit("payment_created", sec["id"], None, {"payment_id": pid, "bill_id": bill_id, "member_id": member_id,
                                                  "amount_kop": line["amount_kop"], "yk_id": yk_id})
    return Link(payment=db.one("SELECT * FROM payments WHERE id = ?", (pid,)), created=True)


def issue_bill(bill_id: int, actor_tg_id: int | None = None, skip: set = frozenset()) -> tuple[dict, list]:
    """Ссылки по строкам утверждённого счёта (кроме skip — их спишем автоплатежом после ✅ тренера).
    → ({member_id: Link}, проблемы). Счёт → sent."""
    bill = billing.get_bill(bill_id)
    if bill["status"] not in ("approved", "sent"):
        raise billing.BillError("Счёт ещё не утверждён")
    links, problems = {}, []
    for line in billing.bill_lines(bill_id):
        if line["member_id"] in skip:
            continue
        link = ensure_link(bill_id, line["member_id"])
        links[line["member_id"]] = link
        if link.error and link.error != "nothing":
            problems.append(link.text)
    if db.run("UPDATE bills SET status = 'sent' WHERE id = ? AND status = 'approved'", (bill_id,)):
        db.audit("bill_sent", bill["section_id"], actor_tg_id, {
            "bill_id": bill_id, "payments": sum(1 for x in links.values() if x.payment), "problems": problems})
    return links, problems


# ---------- автоплатёж сохранённой картой ----------

def autopay_opted_out(member_id: int, payer_tg_id: int) -> bool:
    row = db.one("SELECT enabled FROM saved_methods WHERE member_id = ? AND payer_tg_id = ?", (member_id, payer_tg_id))
    return row is not None and not row["enabled"]


def saved_method(member_id: int):
    """Включённая сохранённая карта ребёнка; плательщик всё ещё привязан к нему и с телефоном для чека."""
    return db.one("SELECT s.*, g.phone FROM saved_methods s JOIN guardians g "
                  "ON g.member_id = s.member_id AND g.tg_id = s.payer_tg_id "
                  "WHERE s.member_id = ? AND s.enabled = 1 AND g.phone IS NOT NULL "
                  "ORDER BY s.created_at DESC LIMIT 1", (member_id,))


def autopay_candidates(bill_id: int) -> list[dict]:
    """Строки счёта к списанию: сумма > 0, активного платежа нет, есть включённая карта."""
    out = []
    for line in billing.bill_lines(bill_id):
        if line["amount_kop"] <= 0 or active_payment("bill", bill_id, line["member_id"]) is not None:
            continue
        method = saved_method(line["member_id"])
        if method is not None:
            out.append({"member_id": line["member_id"], "name": line["name"], "amount_kop": line["amount_kop"],
                        "method": method})
    return out


def charge_saved(bill_id: int, member_id: int, actor_tg_id: int | None = None) -> Link:
    """Списание с сохранённой карты без ссылки (autopay = 1). Ошибка → строка удалена, Link.error = failed."""
    bill = billing.get_bill(bill_id)
    sec = db.one("SELECT * FROM sections WHERE id = ?", (bill["section_id"],))
    line = db.one("SELECT bl.*, m.name FROM bill_lines bl JOIN members m ON m.id = bl.member_id "
                  "WHERE bl.bill_id = ? AND bl.member_id = ?", (bill_id, member_id))
    method = saved_method(member_id)
    if line is None or line["amount_kop"] <= 0 or bill["status"] not in ("approved", "sent"):
        return Link(error="nothing", text="нечего списывать")
    if method is None:
        return Link(error="no_card", text=f"{line['name']}: сохранённой карты нет или автоплатёж отключён")
    try:
        pid = db.run("INSERT INTO payments (kind, ref_id, member_id, payer_tg_id, amount_kop, autopay) "
                     "VALUES ('bill', ?, ?, ?, ?, 1)", (bill_id, member_id, method["payer_tg_id"], line["amount_kop"]))
    except sqlite3.IntegrityError:
        return Link(payment=active_payment("bill", bill_id, member_id))
    desc = description(sec["title"], bill["month"], line["name"])
    try:
        yk_id, status, _ = _client(sec["id"]).create_payment(
            line["amount_kop"], desc, receipt=mcp_client.make_receipt(line["amount_kop"], desc, phone=method["phone"]),
            payment_method_id=method["yk_method_id"])
    except mcp_client.McpUnknownOutcome as e:
        # Деньги могли списаться: строку (yk_id NULL) оставляем — она держит индекс одного активного платежа,
        # ссылку родителю не шлём, повторно не списываем. Разбирается тренер в кабинете ЮKassa.
        db.audit("autopay_unknown", sec["id"], actor_tg_id, {"payment_id": pid, "bill_id": bill_id,
                                                             "member_id": member_id, "error": str(e)})
        log.error("autopay %s: неизвестный исход: %s", desc, e)
        return Link(error="unknown", text=f"{line['name']}: ЮKassa не ответила — проверьте платёж в кабинете, "
                                          f"повторно не списываю")
    except Exception as e:
        db.run("DELETE FROM payments WHERE id = ?", (pid,))
        db.audit("autopay_failed", sec["id"], actor_tg_id, {"bill_id": bill_id, "member_id": member_id,
                                                            "error": str(e)})
        log.error("autopay %s: %s", desc, e)
        return Link(error="failed", text=f"{line['name']}: списать не получилось — {mcp_client.short_error(e)}")
    db.run("UPDATE payments SET yk_id = ?, status = ?, updated_at = datetime('now') WHERE id = ?",
           (yk_id, "waiting_for_capture" if status == "waiting_for_capture" else "pending", pid))
    db.audit("autopay_created", sec["id"], actor_tg_id, {"payment_id": pid, "bill_id": bill_id,
                                                         "member_id": member_id, "amount_kop": line["amount_kop"],
                                                         "yk_id": yk_id})
    return Link(payment=db.one("SELECT * FROM payments WHERE id = ?", (pid,)), created=True)


def set_autopay(payer_tg_id: int, enabled: bool) -> int:
    """/autopay off|on в личке родителя. → сколько карт затронуто."""
    rows = db.q("SELECT s.member_id, m.section_id FROM saved_methods s JOIN members m ON m.id = s.member_id "
                "WHERE s.payer_tg_id = ?", (payer_tg_id,))
    n = db.run("UPDATE saved_methods SET enabled = ? WHERE payer_tg_id = ?", (int(enabled), payer_tg_id))
    for sid in {r["section_id"] for r in rows}:
        db.audit("autopay_on" if enabled else "autopay_off", sid, payer_tg_id,
                 {"members": [r["member_id"] for r in rows if r["section_id"] == sid]})
    return n


# ---------- опрос статусов ----------

def poll_once() -> list[tuple]:
    """Один проход по неоплаченным. → события: ('succeeded', payment, paid_kop) | ('mismatch', payment, paid_kop)
    | ('canceled', payment, None). Ошибка по одному платежу не мешает остальным."""
    rows = db.q("SELECT p.*, m.section_id, m.name FROM payments p JOIN members m ON m.id = p.member_id "
                "WHERE p.status IN ('pending', 'waiting_for_capture') AND p.yk_id IS NOT NULL ORDER BY p.id")
    events = []
    for r in rows:
        try:
            info = _client(r["section_id"]).get_payment_info(r["yk_id"])
            status, paid_kop, method_id = info["status"], info["paid_kop"], info["method_id"]
        except Exception as e:
            log.warning("get_payment %s: %s", r["yk_id"], e)
            continue
        if status == r["status"]:
            continue
        if status == "succeeded":
            with db.transaction():
                changed = db.run("UPDATE payments SET status = 'succeeded', paid_kop = ?, updated_at = datetime('now') "
                                 "WHERE id = ? AND status IN ('pending', 'waiting_for_capture')", (paid_kop, r["id"]))
                if not changed:
                    continue
                # Карту сохраняем, только если сами просили save_payment_method='required': ответ MCP не говорит,
                # сохранена ли она (поля saved нет), а payment_method_id есть у любого платежа.
                if method_id and r["payer_tg_id"] and r["save_requested"] and not r["autopay"]:
                    # /autopay off родителя не перетираем: enabled остаётся как был.
                    db.run("INSERT INTO saved_methods (member_id, payer_tg_id, yk_method_id, title) VALUES (?, ?, ?, ?) "
                           "ON CONFLICT (member_id, payer_tg_id) DO UPDATE SET yk_method_id = excluded.yk_method_id, "
                           "title = excluded.title",
                           (r["member_id"], r["payer_tg_id"], method_id,
                            f"*{info['card_last4']}" if info.get("card_last4") else None))
                db.audit("payment_succeeded", r["section_id"], None, {
                    "payment_id": r["id"], "yk_id": r["yk_id"], "paid_kop": paid_kop,
                    "amount_kop": r["amount_kop"], "card_saved": bool(method_id)})
            events.append(("succeeded", r, paid_kop))
            if paid_kop != r["amount_kop"]:
                events.append(("mismatch", r, paid_kop))
        elif status == "canceled":
            if db.run("UPDATE payments SET status = 'canceled', updated_at = datetime('now') "
                      "WHERE id = ? AND status IN ('pending', 'waiting_for_capture')", (r["id"],)):
                db.audit("payment_canceled", r["section_id"], None, {"payment_id": r["id"], "yk_id": r["yk_id"]})
                events.append(("canceled", r, None))
        elif status == "waiting_for_capture":
            db.run("UPDATE payments SET status = 'waiting_for_capture', updated_at = datetime('now') WHERE id = ?",
                   (r["id"],))
    return events


# ---------- отчёт и статусы ----------

def bill_status(bill_id: int) -> list[dict]:
    """По каждой строке счёта: имя, сумма, активный платёж (или None)."""
    out = []
    for line in billing.bill_lines(bill_id):
        out.append({"member_id": line["member_id"], "name": line["name"], "amount_kop": line["amount_kop"],
                    "line": line, "payment": active_payment("bill", bill_id, line["member_id"])})
    return out


def report_text(bill_id: int) -> str:
    """«Футбол 2016 · декабрь: оплатили 2 из 4 · 10 500 из 23 000 ₽» + ✅/⏳ по детям."""
    bill = billing.get_bill(bill_id)
    sec = db.one("SELECT title FROM sections WHERE id = ?", (bill["section_id"],))
    rows = bill_status(bill_id)
    due = [r for r in rows if r["amount_kop"] > 0]
    paid = [r for r in due if r["payment"] is not None and r["payment"]["status"] == "succeeded"]
    refunded = {r["member_id"]: refunded_kop(r["payment"]["id"]) for r in paid}
    # Возврат уменьшает и оплаченное, и итог: отменённое занятие больше не к оплате.
    paid_sum = sum(r["payment"]["paid_kop"] - refunded[r["member_id"]] for r in paid)
    total = sum(r["amount_kop"] for r in due) - sum(refunded.values())
    lines = [f"{sec['title']} · {fmt.MONTHS[int(bill['month'][5:7]) - 1]}: оплатили {len(paid)} из {len(due)} · "
             f"{fmt.rub(paid_sum).replace(' ₽', '')} из {fmt.rub(total)}"]
    for r in rows:
        if r["amount_kop"] <= 0:
            lines.append(f"➖ {r['name']} — 0 ₽")
        elif r in paid and refunded[r["member_id"]]:
            net = r["payment"]["paid_kop"] - refunded[r["member_id"]]
            lines.append(f"✅ {r['name']} — {fmt.rub(net)} (возврат {fmt.rub(refunded[r['member_id']])})")
        else:
            mark = "✅" if r in paid else "⏳"
            lines.append(f"{mark} {r['name']} — {fmt.rub(r['amount_kop'])}")
    return "\n".join(lines)


def refunded_kop(payment_id: int) -> int:
    """Сколько уже вернули по платежу (возвраты со статусом done)."""
    return db.one("SELECT COALESCE(SUM(amount_kop), 0) s FROM refunds WHERE payment_id = ? AND status = 'done'",
                  (payment_id,))["s"]


def report_message_id(bill_id: int) -> int | None:
    row = db.one("SELECT details FROM audit_log WHERE action = 'bill_report_posted' "
                 "AND json_extract(details, '$.bill_id') = ? ORDER BY id DESC LIMIT 1", (bill_id,))
    if row is None:
        return None
    return json.loads(row["details"]).get("message_id")


def bill_for_month(section_id: int, month: str):
    return db.one("SELECT * FROM bills WHERE section_id = ? AND month = ?", (section_id, month))
