"""Тесты /demo без сети: MCP, Telegram и LLM — заглушки.

    python tests/test_demo.py
"""
import json
import sys
import threading
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram)

import actions  # noqa: E402,F401
import billing  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import demo  # noqa: E402
import llm_parse  # noqa: E402
import main  # noqa: E402
import messages  # noqa: E402
import section  # noqa: E402

JURY = 4242
USER = {"id": JURY, "first_name": "Жюри"}


class SyncThread:
    def __init__(self, target, args=(), **_):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


messages.threading.Thread = SyncThread      # разбор в тестах — сразу
messages._typing = lambda chat_id, stop: None
_msg_id = [100]


def say(text, chat_id=JURY, chat_type="private", user=USER):
    _msg_id[0] += 1
    main.dispatch({"update_id": _msg_id[0], "message": {"message_id": _msg_id[0], "from": user, "text": text,
                                                        "chat": {"id": chat_id, "type": chat_type}}})


def sent_to(chat_id):
    return [p for m, p in tp.fake_tg.sent if m == "sendMessage" and p.get("chat_id") == chat_id]


def test_demo_creates_section_and_scenario():
    tp.fake_tg.sent.clear()
    say("/demo")
    sec = section.by_chat(JURY)
    assert sec is not None and sec["title"] == "Демо · Футбол" and sec["owner_tg_id"] == JURY and demo.is_demo(sec)
    kids = {m["name"]: m["id"] for m in section.members(sec["id"])}
    assert set(kids) == {"Лёша", "Маша", "Петя", "Ваня"}
    assert set(section.member_days(kids["Лёша"])) == {0, 2}
    g = db.q("SELECT * FROM guardians WHERE tg_id = ?", (JURY,))
    assert len(g) == 4 and all(r["phone"] is None for r in g)
    assert db.one("SELECT count(*) n FROM absences WHERE member_id = ?", (kids["Лёша"],))["n"] == 1
    texts = [m["text"] for m in sent_to(JURY)]
    scen = texts[0]
    assert scen.startswith("Демо-секция готова.") and "5555 5555 5555 4444" in scen
    for step in ("1. Напишите «Маши в среду не будет»", "2. /bill", "3. «В понедельник", "4. /bill 20",
                 "5. /ask пришли чеки по Маше — агент сам достанет чеки из ЮKassa", "6. /report — итоги месяца",
                 "Ещё: /agent — все предложения агента, которые ждут решения"):
        assert step in scen, step
    assert sent_to(JURY)[1]["reply_markup"]["keyboard"][0][0]["request_contact"] is True   # кнопка телефона
    # Поделился номером — телефон во всех четырёх строках.
    main.dispatch({"update_id": 1, "message": {"message_id": 1, "from": USER, "chat": {"id": JURY, "type": "private"},
                                               "contact": {"user_id": JURY, "phone_number": "+79161234567"}}})
    assert {r["phone"] for r in db.q("SELECT phone FROM guardians WHERE tg_id = ?", (JURY,))} == {"79161234567"}


def test_scenario_dates():
    sat = date(2026, 12, 5)
    sid = section.by_chat(JURY)["id"]
    scen = demo.scenario(sid, True, today=sat)
    assert "3. «В понедельник 7-го тренировки не будет»" in scen and "4. /bill 2027-01" in scen
    assert demo.lesha_skip_day(sat) == date(2026, 12, 2)
    assert "4. /bill 2027-02" in demo.scenario(sid, True, today=date(2027, 1, 31))


def test_private_text_parsed_in_demo():
    sid = section.by_chat(JURY)["id"]
    masha = next(m["id"] for m in section.members(sid) if m["name"] == "Маша")
    golden = {"type": "absence", "children": [{"child_id": masha, "as_written": "Маши"}],
              "dates": [{"kind": "weekday", "weekday": 2}], "range": None, "reason": None, "collection": None,
              "question": None, "confidence": 0.95, "ambiguity": None}
    calls = []
    llm_parse.call_llm = lambda s, u: calls.append(u) or json.dumps(golden, ensure_ascii=False)
    tp.fake_tg.sent.clear()
    say("Маши в среду не будет")
    assert calls, "личка демо-секции должна уйти в разбор"
    assert db.one("SELECT count(*) n FROM absences WHERE member_id = ?", (masha,))["n"] == 1
    assert any("Маша" in m["text"] for m in sent_to(JURY))
    # Обычная личка (не демо) в разбор не идёт.
    calls.clear()
    say("Маши в среду не будет", chat_id=999, user={"id": 999, "first_name": "Чужой"})
    assert not calls


def test_bill_in_demo_dm_even_with_group_section():
    # Жюри — ещё и тренер настоящей группы: /bill в личке берёт демо-секцию, а не «у вас несколько секций».
    section.setup(-777, JURY, section.parse_setup("Секция жюри; Вт 18:00; 700"))
    tp.fake_tg.sent.clear()
    say("/bill 2026-12")
    texts = [m["text"] for m in sent_to(JURY)]
    assert texts and "Демо · Футбол" in texts[0] and "несколько секций" not in texts[0], texts
    bill = billing.get_bill(db.one("SELECT id FROM bills WHERE section_id = ?",
                                   (section.by_chat(JURY)["id"],))["id"])
    assert bill["month"] == "2026-12"
    rows = {r["name"]: r["amount_kop"] for r in billing.bill_lines(bill["id"])}
    assert rows["Лёша"] < rows["Петя"]                                            # пропуск Лёши учтён


def test_demo_again_resets():
    sec = section.by_chat(JURY)
    sid = sec["id"]
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-14')", (sid,))
    import ratelimit
    ratelimit.DEMO_RESET._hits.clear()                                            # прошло больше 30 с
    tp.fake_tg.sent.clear()
    say("/demo")
    assert section.by_chat(JURY)["id"] == sid                                     # та же секция
    assert db.one("SELECT count(*) n FROM bills WHERE section_id = ?", (sid,))["n"] == 0
    assert db.one("SELECT count(*) n FROM cancellations WHERE section_id = ?", (sid,))["n"] == 0
    n_abs = db.one("SELECT count(*) n FROM absences a JOIN members m ON m.id = a.member_id WHERE m.section_id = ?",
                   (sid,))["n"]
    assert n_abs == 1                                                             # только пропуск Лёши из сидов
    assert {r["phone"] for r in db.q("SELECT phone FROM guardians WHERE tg_id = ?", (JURY,))} == {"79161234567"}
    texts = [m["text"] for m in sent_to(JURY)]
    assert texts[0].startswith("Демо-секция сброшена") and not any("телефон" in t for t in texts)  # не спрашиваем
    assert len(texts) == 2 and sent_to(JURY)[1]["reply_markup"]["is_persistent"]   # + клавиатура сценария
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'demo_restarted' AND section_id = ?", (sid,))


def test_demo_texts_say_here_not_group():
    """В демо «чат секции» — личка: никаких «напишу в группу»; в обычной группе тексты прежние."""
    import actions as act
    import payments_ui
    from datetime import datetime
    sec = section.by_chat(JURY)
    ctx = act.build_ctx(sec["id"], USER, now=datetime(2026, 12, 5, 12))
    assert ctx.in_dm
    canc = llm_parse.normalize({"type": "cancellation", "children": [], "dates": [{"kind": "date", "day": 14}],
                                "range": None, "reason": None, "collection": None, "question": None,
                                "confidence": 0.9, "ambiguity": None})
    r = llm_parse.resolve(canc, ctx, "В понедельник 14-го тренировки не будет")
    assert "После ✅ напишу сюда" in r.coach_text and "в группу" not in r.coach_text, r.coach_text
    group_sec = section.by_chat(-777)
    gctx = act.build_ctx(group_sec["id"], USER, now=datetime(2026, 12, 5, 12))
    canc2 = llm_parse.normalize({**canc, "dates": [{"kind": "date", "day": 15}]})
    assert "напишу в группу" in llm_parse.resolve(canc2, gctx, "Во вторник 15-го не будет").coach_text

    # ✅ отмены в демо: «✅ Отменил.»; сводка после счёта: «Отчёт об оплатах — ниже».
    pid = act._new_proposal(sec["id"], "cancel", {"cancel_days": ["2026-12-14"], "reason": None})
    tp.fake_tg.sent.clear()
    import callbacks
    callbacks.handle({"id": "cq", "from": {"id": JURY}, "data": f"k:{pid}:y",
                      "message": {"message_id": 5, "chat": {"id": JURY}, "text": "Я понял так"}})
    edit = [p["text"] for m, p in tp.fake_tg.sent if m == "editMessageText"][-1]
    assert edit.endswith("✅ Отменил."), edit
    gpid = act._new_proposal(group_sec["id"], "cancel", {"cancel_days": ["2026-12-15"], "reason": None})
    callbacks.handle({"id": "cq", "from": {"id": JURY}, "data": f"k:{gpid}:y",
                      "message": {"message_id": 6, "chat": {"id": JURY}, "text": "Я понял так"}})
    edit = [p["text"] for m, p in tp.fake_tg.sent if m == "editMessageText"][-1]
    assert edit.endswith("✅ Отменил и написал в группу."), edit

    bill, _, _ = billing.prepare_bill(sec["id"], "2026-12", JURY)
    billing.approve(bill["id"], JURY, billing.bill_version(bill["id"]))
    tp.fake_tg.sent.clear()
    payments_ui.dispatch_bill(bill["id"], JURY)
    summary = [m["text"] for m in sent_to(JURY) if m["text"].startswith("Счёт за")][-1]
    assert "Отчёт об оплатах — ниже." in summary, summary


def test_demo_in_group_points_to_dm():
    tp.fake_tg.sent.clear()
    say("/demo", chat_id=-777, chat_type="group")
    assert "в личке" in sent_to(-777)[0]["text"]
    assert section.by_chat(-777)["title"] == "Секция жюри"                        # группу не трогаем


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
