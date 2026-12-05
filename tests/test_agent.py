"""Тесты агента без сети: возвраты, напоминания, автоплатёж, /agent. MCP и Telegram — заглушки из test_payments.

    python tests/test_agent.py
"""
import sys
import threading
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram, демо-секция)

import actions  # noqa: E402,F401  (регистрирует кнопки k:)
import agent  # noqa: E402
import agent_ui  # noqa: E402
import billing  # noqa: E402
import callbacks  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import payments  # noqa: E402
import payments_ui  # noqa: E402

COACH, A, B = tp.COACH, tp.A, tp.B
NBSP = " "


class SyncThread:
    """Потоки агента в тестах выполняются сразу."""
    def __init__(self, target, args=(), **_):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


threading.Thread = SyncThread


def demo(paid=(), phone_b=True):
    """Утверждённый декабрь, ссылки выпущены; paid — кто уже оплатил (карта сохранена с *4444)."""
    sid, ids, bill_id = tp.setup_demo()
    if phone_b:
        db.run("UPDATE guardians SET phone = '79005556677' WHERE tg_id = ?", (B,))
    payments_ui.dispatch_bill(bill_id, COACH)
    for name in paid:
        p = tp.pay_row(bill_id, ids[name])
        tp.mcp.status[p["yk_id"]] = ("succeeded", p["amount_kop"], f"pm-{name}", "4444")
    for e in payments.poll_once():
        payments_ui.handle_event(*e)
    tp.fake_tg.sent.clear()
    return sid, ids, bill_id


def press(user_id, data, text=""):
    callbacks.handle({"id": "cq", "from": {"id": user_id}, "data": data,
                      "message": {"message_id": 77, "chat": {"id": user_id}, "text": text}})


def proposals_to_coach():
    out = []
    for m in tp.fake_tg.to(COACH):
        kb = (m.get("reply_markup") or {}).get("inline_keyboard") or []
        if kb and kb[0][0]["callback_data"].startswith("a:"):
            out.append((m["text"], kb[0][0]["callback_data"], kb[0][0]["text"]))
    return out


def answers():
    return [p.get("text") for m, p in tp.fake_tg.sent if m == "answerCallbackQuery"]


def edits():
    return [p["text"] for m, p in tp.fake_tg.sent if m == "editMessageText"]


# ---------------- 1. возврат ----------------

def test_refund_after_coach_confirms_cancel():
    sid, ids, bill_id = demo(paid=("Лёша", "Маша"))
    # Тренер подтверждает отмену Пн 14 дек — тем же путём, что из группы (кнопка k:).
    pid = actions._new_proposal(sid, "cancel", {"cancel_days": ["2026-12-14"], "reason": None})
    press(COACH, f"k:{pid}:y")
    props = proposals_to_coach()
    assert len(props) == 1, props
    text, data, button = props[0]
    assert text == "🤖 Отменено Пн 14 дек. За Лёшу и Машу это занятие уже оплачено — вернуть по 500 ₽?", text
    assert button == "✅ Вернуть"
    agent_ui.after_cancel(sid, ["2026-12-14"])                                     # то же событие — без дубля
    assert len(proposals_to_coach()) == 1
    assert not tp.mcp.refunds                                                     # до ✅ денег не трогаем

    press(COACH, data)
    assert [(r[1], r[2]) for r in tp.mcp.refunds] == [(50000, "Возврат за отменённое занятие Пн 14 дек")] * 2
    assert tp.mcp.refunds[0][3]["customer"]["phone"] == "79001112233"
    assert tp.mcp.refunds[0][3]["items"][0]["amount"]["value"] == "500.00"
    rows = agent.refund_rows(sid, "2026-12-14")
    assert {r["status"] for r in rows} == {"done"} and all(r["yk_refund_id"] for r in rows)
    assert all(r["approved_by"] == COACH for r in rows)
    to_a = [m["text"] for m in tp.fake_tg.to(A)]
    assert f"↩️ Вернули 500 ₽ за отменённое Пн 14 дек (Лёша), деньги придут на карту." in to_a, to_a
    assert any("✅ Вернул: Лёша 500" in e for e in edits())

    # Отчёт в группе отредактирован на месте: оплачено за вычетом возвратов.
    chat = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid,))["chat_id"]
    report = tp.fake_tg.to(chat, "editMessageText")[-1]
    assert report["message_id"] == payments.report_message_id(bill_id)
    assert not [m for m in tp.fake_tg.to(chat) if "оплатили" in m["text"]]       # новое сообщение не публикуем
    assert f"✅ Маша — 5{NBSP}500 ₽ (возврат 500 ₽)" in report["text"], report["text"]  # 6 000 − 500
    assert f"✅ Лёша — 3{NBSP}500 ₽ (возврат 500 ₽)" in report["text"]
    assert f"оплатили 2 из 4 · 9{NBSP}000 из 22{NBSP}000 ₽" in report["text"], report["text"]  # 23 000 − 2 × 500

    press(COACH, data)                                                            # повторное нажатие
    assert answers()[-1] == "Уже обработано" and len(tp.mcp.refunds) == 2
    acts = {r["action"] for r in db.q("SELECT action FROM audit_log WHERE section_id = ?", (sid,))}
    assert {"proposal_created", "proposal_approved", "refund_done", "sessions_canceled"} <= acts


def test_refund_only_paid_and_not_skipped():
    sid, ids, bill_id = demo(paid=("Лёша", "Маша", "Ваня"))
    # Ср 2 дек: у Лёши это пропуск (уже вычтен), Петя не оплатил → вернуть только Маше и Ване.
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-02')", (sid,))
    agent_ui.after_cancel(sid, ["2026-12-02"])
    text = proposals_to_coach()[0][0]
    assert "За Машу и Ваню это занятие уже оплачено" in text and "Лёш" not in text and "Пет" not in text, text
    agent_ui.after_cancel(sid, ["2026-12-21"])                                   # Пн 21: Лёша, Маша, Ваня
    assert len(proposals_to_coach()) == 2
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-05')", (sid,))
    assert agent.propose_refund(sid, "2026-12-05") is None                       # суббота — занятия не было


def test_refund_rejected_and_overpay_guard():
    sid, ids, bill_id = demo(paid=("Лёша", "Маша"))
    agent_ui.after_cancel(sid, ["2026-12-14"])
    press(COACH, proposals_to_coach()[0][1].replace(":y", ":n"))
    assert not tp.mcp.refunds and {r["status"] for r in agent.refund_rows(sid, "2026-12-14")} == {"rejected"}

    agent_ui.after_cancel(sid, ["2026-12-16"])
    masha = tp.pay_row(bill_id, ids["Маша"])
    tp.mcp.refunds.append((masha["yk_id"], masha["paid_kop"] - 10000, "раньше вернули вручную", None))
    press(COACH, proposals_to_coach()[-1][1])
    rows = {r["name"]: r["status"] for r in agent.refund_rows(sid, "2026-12-16")}
    assert rows == {"Лёша": "done", "Маша": "failed"}, rows
    assert any("Не вернул: Маша — вернули бы больше оплаченного" in e for e in edits())
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'refund_failed' AND section_id = ?", (sid,))


def test_refund_text_single_and_accusative():
    sid, ids, bill_id = demo(paid=("Маша",))
    agent_ui.after_cancel(sid, ["2026-12-18"])                                   # Пт 18: у Лёши не его день
    assert proposals_to_coach()[0][0] == "🤖 Отменено Пт 18 дек. За Машу это занятие уже оплачено — вернуть 500 ₽?"
    import fmt
    assert [fmt.accusative(n) for n in ("Лёша", "Маша", "Петя", "Ваня", "Иван", "Игорь", "Дима Петров")] ==         ["Лёшу", "Машу", "Петю", "Ваню", "Ивана", "Игоря", "Диму Петрова"]


# ---------------- 2. напоминание ----------------

def test_remind_unpaid():
    sid, ids, bill_id = demo(paid=("Лёша", "Маша"))
    sec = db.one("SELECT * FROM sections WHERE id = ?", (sid,))
    agent_ui.agent_command(sec)
    props = proposals_to_coach()
    assert props[0][0] == f"🤖 Счёт за декабрь: не оплатили 2 из 4 (Петя, Ваня), 6{NBSP}500 ₽ каждый. Напомнить?"
    press(COACH, props[0][1])
    to_b = tp.fake_tg.to(B)
    assert len(to_b) == 1 and "Мягко напоминаю" in to_b[0]["text"] and "Ваня" in to_b[0]["text"]
    assert to_b[0]["reply_markup"]["inline_keyboard"][0][0]["url"] == tp.pay_row(bill_id, ids["Ваня"])["url"]
    assert not tp.fake_tg.to(A)                                                   # Анна всё оплатила
    assert any("Напомнил 1 родителю" in e and "Петя: родитель не привязан" in e for e in edits()), edits()

    tp.fake_tg.sent.clear()
    agent_ui.agent_command(sec)                                                   # в тот же день — не повторяем
    assert not proposals_to_coach()
    # Даже если появится второе предложение по тому же счёту — сутки не прошли, рассылки нет.
    pid, _ = agent.propose(sid, "remind", {"bill_id": bill_id, "date": "другое"})
    press(COACH, f"a:{pid}:y")
    assert len(tp.fake_tg.to(B)) == 0 and "уже напоминал" in edits()[-1]


def test_background_scan_once_a_day_after_a_day():
    sid, ids, bill_id = demo(paid=("Лёша",))
    sent = agent._sent_at(bill_id)
    db.run("UPDATE bills SET status = 'approved' WHERE id <> ? AND status = 'sent'", (bill_id,))  # только эта секция

    def scan(hours):
        before = db.one("SELECT count(*) n FROM proposals WHERE section_id = ?", (sid,))["n"]
        agent_ui.scan_once(now=sent + timedelta(hours=hours))
        return db.one("SELECT count(*) n FROM proposals WHERE section_id = ?", (sid,))["n"] - before

    assert scan(2) == 0                                                           # счёт только что отправлен
    assert scan(25) == 1 and "не оплатили 3 из 4" in proposals_to_coach()[-1][0]
    assert scan(26) == 0                                                          # ждёт решения тренера
    press(COACH, proposals_to_coach()[-1][1].replace(":y", ":n"))
    assert scan(27) == 0                                                          # сегодня уже предлагали
    assert scan(49) == 1                                                          # назавтра — снова
    tp.mcp.status.update({tp.pay_row(bill_id, ids[n])["yk_id"]: ("succeeded", 1, None) for n in ("Маша", "Ваня")})
    payments.poll_once()
    db.run("UPDATE payments SET status = 'succeeded' WHERE ref_id = ?", (bill_id,))
    db.run("INSERT INTO payments (kind, ref_id, member_id, amount_kop, status, paid_kop) "
           "VALUES ('bill', ?, ?, 650000, 'succeeded', 650000)", (bill_id, ids["Петя"]))
    db.run("UPDATE proposals SET status = 'rejected' WHERE section_id = ?", (sid,))
    assert scan(80) == 0                                                          # все оплатили


# ---------------- 3. автоплатёж ----------------

def january(sid):
    bill, _, _ = billing.prepare_bill(sid, "2027-01", COACH)
    assert billing.approve(bill["id"], COACH, billing.bill_version(bill["id"])) == "approved"
    return bill["id"]


def test_card_saved_and_autopay_next_month():
    sid, ids, dec = demo(paid=("Маша",))
    saved = db.one("SELECT * FROM saved_methods WHERE member_id = ?", (ids["Маша"],))
    assert saved["yk_method_id"] == "pm-Маша" and saved["title"] == "*4444" and saved["enabled"] == 1
    jan = january(sid)
    created_before = len(tp.mcp.created)
    payments_ui.dispatch_bill(jan, COACH)
    masha_amount = db.one("SELECT amount_kop FROM bill_lines WHERE bill_id = ? AND member_id = ?",
                          (jan, ids["Маша"]))["amount_kop"]
    assert tp.pay_row(jan, ids["Маша"]) is None                                   # ссылки Маше нет — ждём ✅
    letter = tp.fake_tg.to(A)[0]
    assert "Лёша" in letter["text"] and "Маша" not in letter["text"]
    assert "Карта сохранится для оплаты следующих месяцев" in letter["text"] and "/autopay off" in letter["text"]
    props = proposals_to_coach()
    assert props == [(f"🤖 Списать автоплатежом с сохранённых карт: Маша {payments_ui.fmt.rub(masha_amount)}?",
                      props[0][1], "✅ Списать")], props

    press(COACH, props[0][1])
    assert len(tp.mcp.created) == created_before + 3                              # ссылки Лёше и Ване + Маша
    assert tp.mcp.methods[-1] == "pm-Маша" and tp.mcp.created[-1][3] is None
    p = tp.pay_row(jan, ids["Маша"])
    assert p["autopay"] == 1 and p["url"] is None and p["status"] == "pending"
    tp.mcp.status[p["yk_id"]] = ("succeeded", masha_amount, "pm-Маша", "4444")
    for e in payments.poll_once():
        payments_ui.handle_event(*e)
    msg = tp.fake_tg.to(A)[-1]["text"]
    assert msg.startswith(f"Списали {payments_ui.fmt.rub(masha_amount)} с карты *4444 за январь (Маша), чек на телефон")
    assert "✅ Маша" in payments.report_text(jan)
    acts = {r["action"] for r in db.q("SELECT action FROM audit_log WHERE section_id = ?", (sid,))}
    assert {"autopay_created", "payment_succeeded"} <= acts


def test_autopay_off_and_rejected_and_declined():
    sid, ids, dec = demo(paid=("Маша", "Лёша"))
    # /autopay off в личке
    commands.handle({"message_id": 1, "chat": {"id": A, "type": "private"}, "from": {"id": A}, "text": "/autopay off"})
    assert "Автоплатёж отключён" in tp.fake_tg.to(A)[-1]["text"]
    assert db.one("SELECT count(*) n FROM saved_methods WHERE payer_tg_id = ? AND enabled = 1", (A,))["n"] == 0
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'autopay_off' AND actor_tg_id = ?", (A,))
    jan = january(sid)
    payments_ui.dispatch_bill(jan, COACH)
    assert not proposals_to_coach()                                               # отключено — не предлагаем
    by_desc = {c[1]: c[3] for c in tp.mcp.created}
    assert by_desc["Футбол 2016 · январь · Маша"] is None                         # и карту Анны не сохраняем
    assert by_desc["Футбол 2016 · январь · Ваня"] == "required"                   # у Бориса — как обычно
    assert "Карта сохранится" not in tp.fake_tg.to(A)[-1]["text"]

    payments.set_autopay(A, True)
    feb, _, _ = billing.prepare_bill(sid, "2027-02", COACH)
    billing.approve(feb["id"], COACH, billing.bill_version(feb["id"]))
    payments_ui.dispatch_bill(feb["id"], COACH)
    press(COACH, proposals_to_coach()[-1][1].replace(":y", ":n"))                 # ✏️ → обычные ссылки
    assert tp.pay_row(feb["id"], ids["Маша"])["url"] and not tp.pay_row(feb["id"], ids["Маша"])["autopay"]
    assert "обычные ссылки" in edits()[-1]

    mar, _, _ = billing.prepare_bill(sid, "2027-03", COACH)
    billing.approve(mar["id"], COACH, billing.bill_version(mar["id"]))
    payments_ui.dispatch_bill(mar["id"], COACH)
    press(COACH, proposals_to_coach()[-1][1])
    p = tp.pay_row(mar["id"], ids["Маша"])
    tp.mcp.status[p["yk_id"]] = ("canceled", 0, None)                             # банк отклонил списание
    for e in payments.poll_once():
        payments_ui.handle_event(*e)
    new = tp.pay_row(mar["id"], ids["Маша"])
    assert new["id"] != p["id"] and new["url"] and not new["autopay"]
    assert "Списать с сохранённой карты не получилось" in tp.fake_tg.to(A)[-1]["text"]
    assert "автоплатёж не прошёл" in tp.fake_tg.to(COACH)[-1]["text"]


# ---------------- 4. /agent ----------------

def test_agent_lists_pending():
    sid, ids, bill_id = demo(paid=("Лёша", "Маша"))
    agent_ui.after_cancel(sid, ["2026-12-14"])
    actions._new_proposal(sid, "cancel", {"cancel_days": ["2026-12-18"], "reason": None})
    tp.fake_tg.sent.clear()
    chat = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid,))["chat_id"]
    commands.handle({"message_id": 1, "chat": {"id": chat, "type": "supergroup"}, "from": {"id": COACH},
                     "text": "/agent"})
    texts = [m["text"] for m in tp.fake_tg.to(COACH)]
    assert texts[0] == "🤖 «Футбол 2016»: ждут вашего решения — 3.", texts
    assert any("вернуть по 500" in t for t in texts) and any("Напомнить?" in t for t in texts)
    assert any("Отмена занятия ждёт подтверждения: 2026-12-18" in t for t in texts)
    kinds = [m["reply_markup"]["inline_keyboard"][0][0]["callback_data"][:2] for m in tp.fake_tg.to(COACH)[1:]]
    assert sorted(kinds) == ["a:", "a:", "k:"]
    press(B, proposals_to_coach()[0][1])                                          # не тренер
    assert answers()[-1] == "Решает только тренер секции"


if __name__ == "__main__":
    db.init()
    failed = 0
    tests = [(n, f) for n, f in list(globals().items()) if n.startswith("test_") and callable(f)]
    for name, fn in tests:
        try:
            fn()
            print(f"✓ {name}")
        except Exception as e:
            failed += 1
            import traceback
            print(f"✗ {name}: {type(e).__name__}: {e}")
            traceback.print_exc(limit=4)
    print(f"\n{len(tests) - failed}/{len(tests)} прошло")
    sys.exit(1 if failed else 0)
