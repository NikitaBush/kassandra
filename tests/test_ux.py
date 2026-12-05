"""Тесты удобства: меню команд, демо по кнопкам, /help. Без сети: Telegram и LLM — заглушки.

    python tests/test_ux.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

# Временная БД — ДО первого импорта модулей бота: config читает DB_PATH один раз при импорте.
os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram)

import actions  # noqa: E402,F401
import callbacks  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import demo  # noqa: E402
import demo_ui  # noqa: E402,F401
import llm_parse  # noqa: E402
import main  # noqa: E402
import messages  # noqa: E402
import ratelimit  # noqa: E402
import section  # noqa: E402
import tg  # noqa: E402

JURY = {"id": 5151, "first_name": "Жюри"}
STRANGER = {"id": 5252, "first_name": "Чужой"}
_ids = iter(range(80_000, 10**9))


class SyncThread:
    def __init__(self, target, args=(), **_):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


messages.threading.Thread = SyncThread      # разбор — сразу
messages._typing = lambda chat_id, stop: None


def say(text: str, user=JURY, chat_id=None, chat_type="private") -> None:
    n = next(_ids)
    main.dispatch({"update_id": n, "message": {"message_id": n, "from": user, "text": text,
                                               "chat": {"id": chat_id or user["id"], "type": chat_type}}})


def press(user: dict, data: str, chat_id: int) -> None:
    callbacks.handle({"id": "cq", "from": user, "data": data,
                      "message": {"message_id": next(_ids), "chat": {"id": chat_id}, "text": "Сценарий"}})


def sent(chat_id: int) -> list[dict]:
    return [p for m, p in tp.fake_tg.sent if m == "sendMessage" and p.get("chat_id") == chat_id]


def answers() -> list[dict]:
    return [p for m, p in tp.fake_tg.sent if m == "answerCallbackQuery"]


def start_demo() -> int:
    tp.setup_demo()                                   # свежие заглушки Telegram/MCP
    ratelimit.DEMO_RESET._hits.clear()
    ratelimit.PARSE_MINUTE._hits.clear()
    tp.fake_tg.sent.clear()
    say("/demo")
    return section.by_chat(JURY["id"])["id"]


def test_menu_two_scopes_and_failure_safe():
    tp.setup_demo()
    tp.fake_tg.sent.clear()
    commands.setup_menu()
    calls = [p for m, p in tp.fake_tg.sent if m == "setMyCommands"]
    assert [c["scope"] for c in calls] == [{"type": "all_private_chats"}, {"type": "all_group_chats"}]
    private = {c["command"]: c["description"] for c in calls[0]["commands"]}
    group = [c["command"] for c in calls[1]["commands"]]
    assert private["demo"] == "Попробовать бота (демо-секция)" and private["autopay"] == "Автоплатёж вкл/выкл"
    assert list(private) == ["demo", "bill", "agent", "ask", "report", "autopay", "help"]
    assert group == ["setup", "kids", "invite", "bill", "report", "agent", "ask", "section", "shop", "help"]
    assert all(c["description"] for c in calls[1]["commands"])

    def broken(method, params=None, http_timeout=15):
        raise tg.TelegramError(f"{method}: 400 Bad Request")

    saved, tg.call = tg.call, broken
    try:
        commands.setup_menu()                                            # не падает — только warning
    finally:
        tg.call = saved


def test_demo_buttons_under_scenario():
    start_demo()
    scen = sent(JURY["id"])[0]
    rows = scen["reply_markup"]["inline_keyboard"]
    assert all(len(r) == 1 for r in rows) and [r[0]["callback_data"] for r in rows] == [f"d:{i}" for i in range(1, 7)]
    labels = [r[0]["text"] for r in rows]
    assert labels[0] == "▶️ 1. Маши в среду не будет" and labels[1] == "▶️ 2. Счёт /bill"
    assert labels[2] == "▶️ 3. Отменить понедельник" and labels[4] == "▶️ 5. Чеки /ask пришли чеки по Маше"
    assert labels[5] == "▶️ 6. Итоги /report"
    steps = demo.steps()
    assert steps[3][1] in scen["text"] and labels[3].endswith(steps[3][1])          # тот же месяц, что в тексте
    assert f"«{steps[2][1]}»" in scen["text"]                                         # тот же понедельник
    assert "Оплатите по кнопке «Оплатить: Маша» тестовой картой 5555 5555 5555 4444" in scen["text"]


def test_step1_records_absence():
    sid = start_demo()
    masha = next(m["id"] for m in section.members(sid) if m["name"] == "Маша")
    golden = {"type": "absence", "children": [{"child_id": masha, "as_written": "Маши"}],
              "dates": [{"kind": "weekday", "weekday": 2}], "range": None, "reason": None, "collection": None,
              "question": None, "confidence": 0.95, "ambiguity": None}
    texts = []
    llm_parse.call_llm = lambda s, u: texts.append(u) or json.dumps(golden, ensure_ascii=False)
    before = db.one("SELECT count(*) n FROM absences WHERE member_id = ?", (masha,))["n"]
    tp.fake_tg.sent.clear()
    press(JURY, "d:1", JURY["id"])
    echo = sent(JURY["id"])[0]
    assert echo["text"] == "<i>👉 Маши в среду не будет</i>" and echo["parse_mode"] == "HTML"
    assert texts and "Маши в среду не будет" in texts[0]                              # ушло в обычный разбор
    assert db.one("SELECT count(*) n FROM absences WHERE member_id = ?", (masha,))["n"] == before + 1
    # Повторное нажатие — как повторное сообщение: пропуск тот же, дубля нет.
    press(JURY, "d:1", JURY["id"])
    assert db.one("SELECT count(*) n FROM absences WHERE member_id = ?", (masha,))["n"] == before + 1


def test_stranger_cannot_press():
    sid = start_demo()
    llm_parse.call_llm = lambda s, u: (_ for _ in ()).throw(AssertionError("разбор не должен запускаться"))
    for chat_id in (JURY["id"], STRANGER["id"]):                                     # в чужой личке и в своей
        tp.fake_tg.sent.clear()
        press(STRANGER, "d:1", chat_id)
        a = answers()
        assert a and a[0]["show_alert"] and "только в вашей демо-секции" in a[0]["text"], a
        assert not sent(JURY["id"]) and not sent(STRANGER["id"])
    tp.fake_tg.sent.clear()
    press(JURY, "d:9", JURY["id"])
    assert answers()[0]["text"] == "Кнопка устарела"


def test_step2_sends_bill():
    sid = start_demo()
    tp.fake_tg.sent.clear()
    press(JURY, "d:2", JURY["id"])
    texts = [p["text"] for p in sent(JURY["id"])]
    assert texts[0] == "<i>👉 /bill</i>", texts
    bill = next(p for p in sent(JURY["id"])[1:] if "Демо · Футбол" in p["text"])
    assert any(b["callback_data"].startswith("b:") for row in bill["reply_markup"]["inline_keyboard"] for b in row)
    assert db.one("SELECT 1 FROM bills WHERE section_id = ?", (sid,))


def test_help_private_and_group():
    tp.setup_demo()
    for chat_id, kind in ((JURY["id"], "private"), (-424242, "group")):
        tp.fake_tg.sent.clear()
        say("/help", chat_id=chat_id, chat_type=kind)
        out = sent(chat_id)
        assert len(out) == 1 and out[0]["text"] == commands.HELP and "parse_mode" not in out[0]
    lines = commands.HELP.splitlines()
    assert 10 <= len(lines) <= 12, len(lines)
    for part in ("Тренеру", "Родителю", "/demo", "/autopay off", "/setup", "/kids", "/invite", "/bill",
                 "/agent", "/report", "/ask", "/shop", "Маши не будет", "Сколько за декабрь?"):
        assert part in commands.HELP, part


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
