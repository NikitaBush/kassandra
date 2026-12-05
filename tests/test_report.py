"""Тесты /report и автоотправки итогов месяца. Без сети: MCP и Telegram — заглушки.

    python tests/test_report.py
"""
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram, демо-секция)

import actions  # noqa: E402,F401
import agent_ui  # noqa: E402
import billing  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import fmt  # noqa: E402
import main  # noqa: E402
import payments  # noqa: E402
import payments_ui  # noqa: E402
import report  # noqa: E402
import section  # noqa: E402

COACH, A = tp.COACH, tp.A
DEC = datetime(2026, 12, 20, 12).date()
_ids = iter(range(50_000, 10**9))


def chat_of(sid: int) -> int:
    return db.one("SELECT chat_id FROM sections WHERE id = ?", (sid,))["chat_id"]


def say(text: str, chat_id: int, user_id: int, chat_type: str = "group") -> None:
    tp.fake_tg.sent.clear()
    n = next(_ids)
    main.dispatch({"update_id": n, "message": {"message_id": n, "chat": {"id": chat_id, "type": chat_type},
                                               "from": {"id": user_id, "first_name": "X"}, "text": text}})


def texts_to(chat_id: int) -> list[str]:
    return [p["text"] for m, p in tp.fake_tg.sent if m == "sendMessage" and p.get("chat_id") == chat_id]


def december_with_events():
    """Счёт разослан; Маша оплатила и получила возврат 500 ₽; отмена Пн 7 дек; пропуски из setup_demo."""
    sid, ids, bill_id = tp.setup_demo()
    payments_ui.dispatch_bill(bill_id, COACH)
    p = tp.pay_row(bill_id, ids["Маша"])
    tp.mcp.status[p["yk_id"]] = ("succeeded", p["amount_kop"], None)
    payments.poll_once()
    db.run("INSERT INTO refunds (payment_id, amount_kop, reason, status) VALUES (?, 50000, 'отмена', 'done')",
           (p["id"],))
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-07')", (sid,))
    return sid, ids, bill_id


def test_month_text_on_demo_data():
    sid, ids, bill_id = december_with_events()
    amount = {r["name"]: r["amount_kop"] for r in billing.bill_lines(bill_id)}
    rub = fmt.rub
    text = report.month_text(sid, "2026-12", DEC)
    lines = text.splitlines()
    assert lines[0] == "📊 Футбол 2016 — итоги декабря", text
    assert lines[1] == (f"Начислено: {rub(sum(amount.values()))} · собрано: {rub(amount['Маша'])} (1 из 4)"), text
    assert lines[2] == "Возвраты: 500 ₽ (1)", text
    assert lines[3] == ("Не оплатили: " + ", ".join(f"{n} {rub(amount[n])}" for n in ("Лёша", "Петя", "Ваня"))), text
    assert lines[4] == "Пропуски: 2 (Лёша Ср 2 дек, Маша Пт 4 дек) · отмены: Пн 7 дек", text
    assert lines[5] == "Автоплатежом: 0 ₽", text
    # Платёж автоплатежом — попадает в свою строку.
    db.run("UPDATE payments SET autopay = 1 WHERE id = ?", (tp.pay_row(bill_id, ids["Маша"])["id"],))
    assert report.month_text(sid, "2026-12", DEC).splitlines()[5] == f"Автоплатежом: {rub(amount['Маша'])}"
    # Другой год — с годом.
    assert report.month_text(sid, "2026-12", datetime(2027, 1, 1).date()).startswith("📊 Футбол 2016 — итоги декабря 2026")


def test_report_command_and_no_bill():
    sid, ids, bill_id = december_with_events()
    chat = chat_of(sid)
    say("/report 2026-12", chat, COACH)
    assert texts_to(chat) == ["Итоги — у вас в личке."]
    assert texts_to(COACH)[0].startswith("📊 Футбол 2016 — итоги декабря"), texts_to(COACH)
    say("/report 2027-03", chat, COACH)
    assert texts_to(COACH) == ["Счёт за март 2027 ещё не выставлен — /bill 2027-03"], texts_to(COACH)
    say("/report 2026-13", chat, COACH)
    assert texts_to(chat) == ["Месяц — в формате ГГГГ-ММ, например /report 2026-12"]
    # Черновик — тоже ещё не выставлен.
    draft, _, _ = billing.prepare_bill(sid, "2027-02", COACH)
    say("/report 2027-02", chat, COACH)
    assert texts_to(COACH)[0].startswith("Счёт за февраль 2027 ещё не выставлен"), texts_to(COACH)
    # Без аргумента — текущий месяц.
    say("/report", chat, COACH)
    assert texts_to(COACH), "ответ тренеру в личку"


def test_not_coach_refused():
    sid, ids, bill_id = december_with_events()
    chat = chat_of(sid)
    say("/report 2026-12", chat, A)
    assert texts_to(chat) == ["Эту команду может вызвать только тренер секции."]
    assert not texts_to(A) and not texts_to(COACH)
    say("/report 2026-12", A, A, chat_type="private")
    assert texts_to(A) == ["Итоги месяца может запросить только тренер секции."]


def test_auto_send_on_first_day_once():
    sid, ids, bill_id = december_with_events()
    empty, _ = section.setup(-987_654, 555, section.parse_setup("Без счёта; Вт 18:00; 700"))  # счёта нет — молчим
    due = {s["id"] for s, m in report.due_reports(datetime(2027, 1, 1, 10, 5))}
    assert sid in due and empty not in due

    def reports(now):
        tp.fake_tg.sent.clear()
        agent_ui.scan_once(now=now)
        return [t for t in texts_to(COACH) + texts_to(555) if t.startswith("📊")]

    assert reports(datetime(2026, 12, 31, 12)) == []                  # не 1-е число
    assert reports(datetime(2027, 1, 1, 9, 30)) == []                 # раньше 10:00
    first = reports(datetime(2027, 1, 1, 10, 5))
    assert len(first) == len(due) and all("итоги декабря 2026" in t for t in first), first
    assert reports(datetime(2027, 1, 1, 11, 5)) == []                 # через час — не повторяем
    assert db.kv_get(f"month_report:{sid}:2026-12")                   # отметка в kv переживёт перезапуск
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'month_report_sent' AND section_id = ?", (sid,))
    assert reports(datetime(2027, 2, 1, 10, 5)) == []                 # за январь счетов не было


def test_demo_scenario_has_report_step():
    import demo
    sid = tp.setup_demo()[0]
    assert "6. /report — итоги месяца" in demo.scenario(sid, True, today=DEC)


if __name__ == "__main__":
    db.init()
    commands.BOT_USERNAME = "u_kassandra_bot"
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
