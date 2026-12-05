"""Тесты четырёх исправлений: повторы MCP без двойных списаний, лимиты частоты, parse_rub, длина ошибок.

    python tests/test_fixes.py
"""
import json
import logging
import sys
import threading
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram, демо-секция)

import actions  # noqa: E402,F401
import agent  # noqa: E402
import agent_ui  # noqa: E402
import ask  # noqa: E402
import billing  # noqa: E402
import callbacks  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import fmt  # noqa: E402
import main  # noqa: E402
import mcp_client  # noqa: E402
import messages  # noqa: E402
import payments  # noqa: E402
import payments_ui  # noqa: E402
import ratelimit  # noqa: E402
import section  # noqa: E402

COACH, A = tp.COACH, tp.A
LONG = "x" * 900 + " TAIL_MARK"           # длинная ошибка ЮKassa: хвост не должен попасть в Telegram


class SyncThread:
    def __init__(self, target, args=(), **_):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


agent_ui.threading.Thread = SyncThread       # исполнение предложений — сразу (это модуль threading целиком)


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.text = []

    def emit(self, record):
        self.text.append(record.getMessage())


capture = LogCapture()
logging.getLogger().addHandler(capture)
logging.getLogger().setLevel(logging.INFO)


def tg_texts():
    return " ".join(str(p.get("text", "")) for _, p in tp.fake_tg.sent)


_ids = iter(range(10_000, 10**9))


def next_id() -> int:
    """Уникальный message_id: одинаковые (chat, message_id) бот второй раз не разбирает."""
    return next(_ids)


def press(user_id, data):
    callbacks.handle({"id": "cq", "from": {"id": user_id}, "data": data,
                      "message": {"message_id": 77, "chat": {"id": user_id}, "text": ""}})


# ---------------- 1. повторы MCP ----------------

def scripted_client(script):
    """McpClient без сети: _rpc отдаёт по очереди исключения/результаты из script."""
    c = mcp_client.McpClient("https://mcp.invalid", "tok")
    c.tools = {n: {"inputSchema": {}} for n in ("create_payment", "create_refund", "get_payment")}
    calls = {"rpc": 0, "connect": 0}

    def connect():
        calls["connect"] += 1
        step = script.pop(0) if script and script[0] == "connect_fail" else None
        if step:
            raise requests.ConnectionError("DNS не ответил")
        c._http = object()

    def rpc(method, params=None):
        calls["rpc"] += 1
        step = script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step

    c.connect, c._rpc = connect, rpc
    return c, calls


OK = {"structuredContent": {"id": "p-1", "status": "pending"}}


def test_read_tools_retry_on_any_network_error():
    for err in (requests.ReadTimeout("read"), requests.ConnectionError("reset")):
        c, calls = scripted_client([err, OK])
        assert c.call_tool("get_payment", {"id": "p-1"}) == {"id": "p-1", "status": "pending"}
        assert calls["rpc"] == 2


def test_write_tools_never_retried_after_send():
    for tool in ("create_payment", "create_refund", "create_invoice"):
        for err in (requests.ReadTimeout("read timed out"), requests.ConnectionError("connection reset"),
                    requests.exceptions.ChunkedEncodingError("оборвалось"), mcp_client._NoAnswer("SSE без ответа")):
            c, calls = scripted_client([err, OK])
            try:
                c.call_tool(tool, {})
                raise AssertionError(f"{tool}/{type(err).__name__}: ждали неизвестный исход")
            except mcp_client.McpUnknownOutcome as e:
                assert "неизвестный исход" in str(e)
            assert calls["rpc"] == 1, (tool, err)                                # второго запроса не было


def test_write_tools_retry_when_surely_not_delivered():
    for first in (requests.ConnectTimeout("connect timeout"), mcp_client._SessionExpired("404 сессия")):
        c, calls = scripted_client([first, OK])
        assert c.call_tool("create_payment", {})["id"] == "p-1" and calls["rpc"] == 2
    c, calls = scripted_client(["connect_fail", OK])                              # упало подключение — запроса не было
    c._http = None
    assert c.call_tool("create_refund", {})["id"] == "p-1" and calls == {"rpc": 1, "connect": 2}


def test_real_post_read_timeout_is_unknown_for_create():
    class Session:
        posts = 0

        def post(self, *a, **kw):
            Session.posts += 1
            raise requests.ReadTimeout("Read timed out")

        def close(self):
            pass

    c = mcp_client.McpClient("https://mcp.invalid", "tok")
    c.tools = {"create_payment": {"inputSchema": {}}}
    c._http = Session()
    c.connect = lambda: setattr(c, "_http", Session())
    try:
        c.call_tool("create_payment", {})
        raise AssertionError("ждали неизвестный исход")
    except mcp_client.McpUnknownOutcome:
        pass
    assert Session.posts == 1


def autopay_january():
    """Маша оплатила декабрь с сохранением карты, январский счёт утверждён и разослан → предложение автоплатежа."""
    sid, ids, dec = tp.setup_demo()
    db.run("UPDATE guardians SET phone = '79005556677' WHERE tg_id = ?", (tp.B,))
    payments_ui.dispatch_bill(dec, COACH)
    p = tp.pay_row(dec, ids["Маша"])
    tp.mcp.status[p["yk_id"]] = ("succeeded", p["amount_kop"], "pm-masha", "4444")
    payments.poll_once()
    bill, _, _ = billing.prepare_bill(sid, "2027-01", COACH)
    billing.approve(bill["id"], COACH, billing.bill_version(bill["id"]))
    tp.fake_tg.sent.clear()
    payments_ui.dispatch_bill(bill["id"], COACH)
    pid = db.one("SELECT id FROM proposals WHERE section_id = ? AND kind = 'autopay'", (sid,))["id"]
    return sid, ids, bill["id"], pid


def test_autopay_unknown_outcome_keeps_row_and_sends_no_link():
    sid, ids, jan, pid = autopay_january()
    calls = []

    def unknown(*a, **kw):
        calls.append(kw.get("payment_method_id"))
        raise mcp_client.McpUnknownOutcome("MCP create_payment: неизвестный исход — запрос ушёл, ответа нет")

    tp.mcp.create_payment = unknown
    letters_before = len(tp.fake_tg.to(A))
    press(COACH, f"a:{pid}:y")
    assert calls == ["pm-masha"]                                                  # одна попытка
    row = tp.pay_row(jan, ids["Маша"])
    assert row is not None and row["yk_id"] is None and row["autopay"] == 1     # строка осталась
    assert len(tp.fake_tg.to(A)) == letters_before                               # родителю ссылку не слали
    coach = [p["text"] for m, p in tp.fake_tg.sent if m == "editMessageText"][-1]
    assert "Маша: ЮKassa не ответила — проверьте платёж в кабинете, повторно не списываю" in coach, coach
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'autopay_unknown' AND section_id = ?", (sid,))
    # Даже спустя время зависшая строка не удаляется и ссылка не создаётся — иначе возможна двойная оплата.
    db.run("UPDATE payments SET created_at = datetime('now', '-1 day') WHERE id = ?", (row["id"],))
    link = payments.ensure_link(jan, ids["Маша"])
    assert link.payment["id"] == row["id"] and not link.created and calls == ["pm-masha"]
    link = payments.charge_saved(jan, ids["Маша"])                               # повторно не списываем
    assert link.payment["id"] == row["id"] and calls == ["pm-masha"]


def test_refund_unknown_outcome_not_repeated():
    sid, ids, bill_id = tp.setup_demo()
    payments_ui.dispatch_bill(bill_id, COACH)
    for n in ("Лёша", "Маша"):
        p = tp.pay_row(bill_id, ids[n])
        tp.mcp.status[p["yk_id"]] = ("succeeded", p["amount_kop"], None)
    payments.poll_once()
    pid, _ = agent.propose_refund(sid, "2026-12-14")
    calls = []

    def unknown(*a, **kw):
        calls.append(a)
        raise mcp_client.McpUnknownOutcome("MCP create_refund: неизвестный исход")

    tp.mcp.create_refund = unknown
    press(COACH, f"a:{pid}:y")
    assert len(calls) == 2                                                        # по одному разу на ребёнка
    rows = agent.refund_rows(sid, "2026-12-14")
    assert {r["status"] for r in rows} == {"failed"}
    edit = [p["text"] for m, p in tp.fake_tg.sent if m == "editMessageText"][-1]
    assert "проверьте в кабинете, повторно не возвращаю" in edit, edit
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'refund_unknown' AND section_id = ?", (sid,))
    press(COACH, f"a:{pid}:y")
    assert len(calls) == 2


# ---------------- 2. лимиты частоты ----------------

def test_window_and_slots():
    now = [0.0]
    w = ratelimit.Window(6, 60, clock=lambda: now[0])
    assert all(w.hit(1) for _ in range(6)) and not w.hit(1) and w.hit(2)
    assert w.retry_in(1) == 60
    now[0] = 60.0
    assert w.hit(1)
    s = ratelimit.Slots(total=2)
    assert s.acquire(1) and not s.acquire(1) and s.acquire(2) and not s.acquire(3)
    s.release(1)
    assert s.acquire(3)


def test_parse_limit_6_per_minute():
    sid, ids, bill_id = tp.setup_demo()
    chat = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid,))["chat_id"]
    started = []
    real = messages.threading.Thread
    messages.threading.Thread = lambda target, args=(), **kw: type("T", (), {
        "start": lambda self: started.append(args[0]["from"]["id"])})()
    ratelimit.PARSE_MINUTE._hits.clear()
    try:
        for i in range(8):
            messages.handle({"message_id": 500 + i, "chat": {"id": chat, "type": "group"}, "from": {"id": A},
                             "text": "Маши в среду не будет"})
        messages.handle({"message_id": 600, "chat": {"id": chat, "type": "group"}, "from": {"id": tp.B},
                         "text": "Вани в пятницу не будет"})
    finally:
        messages.threading.Thread = real
    assert started == [A] * 6 + [tp.B]                                            # 7-е и 8-е — без потока
    assert any("лимит 6/мин" in t for t in capture.text)
    assert not [p for m, p in tp.fake_tg.sent if m == "sendMessage" and p.get("chat_id") == chat
                and "лимит" in p.get("text", "")]                                 # молча


def test_ask_limits():
    sid, ids, bill_id = tp.setup_demo()
    chat = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid,))["chat_id"]
    pending = []
    real_thread, real_ask = commands.threading.Thread, ask.ask
    commands.threading.Thread = lambda target, **kw: type("T", (), {"start": lambda self: pending.append(target)})()
    ask.ask = lambda sec, q, actor, runner=None: "Ответ."
    ratelimit.ASK_HOURLY._hits.clear()

    def say(user, text="/ask кто оплатил?", chat_id=chat):
        tp.fake_tg.sent.clear()
        main.dispatch({"update_id": 1, "message": {"message_id": next_id(),
                                                   "chat": {"id": chat_id, "type": "group"},
                                                   "from": {"id": user}, "text": text}})
        return [p["text"] for m, p in tp.fake_tg.sent if m == "sendMessage" and p["chat_id"] == chat_id]

    try:
        say(COACH)
        assert len(pending) == 1
        assert say(COACH) == ["Я ещё думаю над прошлым вопросом, подождите"] and len(pending) == 1
        # Второй тренер (своя секция) — второй процесс claude; третий — уже нет мест на весь бот.
        sid2, _, _ = tp.setup_demo()
        chat2 = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid2,))["chat_id"]
        db.run("UPDATE sections SET owner_tg_id = 901 WHERE id = ?", (sid2,))
        say(901, chat_id=chat2)
        assert len(pending) == 2
        sid3, _, _ = tp.setup_demo()
        chat3 = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid3,))["chat_id"]
        db.run("UPDATE sections SET owner_tg_id = 902 WHERE id = ?", (sid3,))
        assert say(902, chat_id=chat3) == ["Я ещё думаю над прошлым вопросом, подождите"]
        for job in pending:                                                       # ответы пришли — места свободны
            job()
        pending.clear()
        assert say(902, chat_id=chat3) == ["Отвечу в личку."]
        pending.pop()()
        # 10 в час на пользователя: у COACH уже 1 — добираем до 10, 11-й — отказ.
        for _ in range(9):
            say(COACH)
            pending.pop()()
        texts = say(COACH)
        assert texts and texts[0].startswith("Не больше 10 вопросов в час"), texts
        assert not pending
        assert say(COACH, chat_id=chat) and not pending                         # слот не завис
    finally:
        commands.threading.Thread, ask.ask = real_thread, real_ask


def test_demo_reset_once_per_30s():
    user = {"id": 31337, "first_name": "Жюри"}
    ratelimit.DEMO_RESET._hits.clear()

    def demo_cmd():
        tp.fake_tg.sent.clear()
        main.dispatch({"update_id": 1, "message": {"message_id": next_id(),
                                                   "chat": {"id": 31337, "type": "private"}, "from": user,
                                                   "text": "/demo"}})
        return [p["text"] for m, p in tp.fake_tg.sent if m == "sendMessage"]

    assert demo_cmd()[0].startswith("Демо-секция готова")
    sid = section.by_chat(31337)["id"]
    db.run("INSERT INTO cancellations (section_id, day) VALUES (?, '2026-12-14')", (sid,))
    texts = demo_cmd()
    assert texts[0].startswith("Демо только что сброшено — повторить можно через"), texts
    assert db.one("SELECT 1 FROM cancellations WHERE section_id = ?", (sid,))       # сброса не было


# ---------------- 3. parse_rub ----------------

def test_parse_rub_rejects_nan_inf_and_huge():
    for bad in ("NaN", "nan", "sNaN", "-NaN", "Infinity", "-Infinity", "inf", "1e999999", "1000000,01",
                "2 000 000", "-5", "1,234"):
        assert fmt.parse_rub(bad) is None, bad
    assert fmt.parse_rub("1 000 000") == 100_000_000
    assert fmt.parse_rub("500 ₽") == 50_000 and fmt.parse_rub("1 500,50 руб") == 150_050


# ---------------- 4. длина ошибок в Telegram ----------------

def test_long_yookassa_errors_trimmed_for_telegram():
    assert len(mcp_client.short_error(LONG)) == 200 and mcp_client.short_error("коротко") == "коротко"
    sid, ids, bill_id = tp.setup_demo()

    def fail(*a, **kw):
        raise mcp_client.McpError(LONG)

    tp.mcp.create_payment = fail
    capture.text.clear()
    payments_ui.dispatch_bill(bill_id, COACH)                                    # сводка тренеру с ошибками
    summary = tp.fake_tg.to(COACH)[-1]["text"]
    assert "ЮKassa не создала платёж" in summary and "TAIL_MARK" not in tg_texts()
    assert all(len(line) < 260 for line in summary.splitlines())
    assert any("TAIL_MARK" in t for t in capture.text)                           # полный текст — в логе

    # возврат
    tp.mcp.create_payment = tp.FakeMCP.create_payment.__get__(tp.mcp)
    payments_ui.dispatch_bill(bill_id, COACH, retry=True)
    p = tp.pay_row(bill_id, ids["Маша"])
    tp.mcp.status[p["yk_id"]] = ("succeeded", p["amount_kop"], None)
    payments.poll_once()
    tp.mcp.create_refund = fail
    pid, _ = agent.propose_refund(sid, "2026-12-14")
    capture.text.clear()
    tp.fake_tg.sent.clear()
    press(COACH, f"a:{pid}:y")
    assert "Не вернул: Маша —" in tg_texts() and "TAIL_MARK" not in tg_texts()
    assert any("TAIL_MARK" in t for t in capture.text)

    # /shop
    import os
    os.environ["LONGERR_MCP_TOKEN"] = "tok-long"
    sec = db.one("SELECT * FROM sections WHERE id = ?", (sid,))
    try:
        section.bind_shop(sec, COACH, "1234567", "LONGERR_MCP_TOKEN", probe=fail)
        raise AssertionError("ждали ошибку")
    except section.SetupError as e:
        assert "TAIL_MARK" not in str(e) and len(str(e)) < 300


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
