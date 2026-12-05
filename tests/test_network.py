"""Тесты устойчивости к нестабильной сети. Без сети: HTTP подменён заглушками, время — фиктивное.

    python tests/test_network.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

import requests

# Временная БД — ДО первого импорта модулей бота: config читает DB_PATH один раз при импорте.
os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "test.db")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import tg  # noqa: E402

REAL_TG_CALL = tg.call                     # test_payments подменяет tg.call заглушкой — сохраним настоящий

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram, демо-секция)

import db  # noqa: E402
import mcp_client  # noqa: E402
import payments_ui  # noqa: E402

mcp_client.TOOLS_FILE = Path(tempfile.mkdtemp()) / "yk_tools.json"   # не трогаем yk_tools.json проекта
TOOLS = [{"name": n, "inputSchema": {}} for n in ("create_payment", "get_payment", "create_refund")]
OK_PAYMENT = {"structuredContent": {"id": "p-1", "status": "pending"}}


# ---------------- заглушки HTTP ----------------

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Resp:
    def __init__(self, body=None, sse_lines=None, on_line=None, status=200):
        self.status_code = status
        self.body = body
        self.sse_lines = sse_lines
        self.on_line = on_line
        self.headers = {"Mcp-Session-Id": "s-1",
                        "Content-Type": "text/event-stream" if sse_lines is not None else "application/json"}
        self.text = json.dumps(body)

    def json(self):
        return self.body

    def iter_lines(self, decode_unicode=False):
        for line in self.sse_lines:
            if self.on_line:
                self.on_line()
            yield line.encode()

    def close(self):
        pass


class Session:
    """HTTP-сессия MCP: initialize/tools/list отвечают сразу, tools/call — по сценарию script."""
    made: list = []

    def __init__(self):
        self.posts, self.closed, self.dead = [], False, False
        Session.made.append(self)

    def post(self, url, json=None, headers=None, timeout=None, stream=None):
        if self.dead:
            raise AssertionError("вызов по мёртвому соединению — должны были переподключиться заранее")
        method = json.get("method")
        self.posts.append((method, timeout))
        rid = json.get("id")
        if method == "initialize":
            return Resp({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "fake"}}})
        if method == "notifications/initialized":
            return Resp(None, status=202)
        if method == "tools/list":
            return Resp({"jsonrpc": "2.0", "id": rid, "result": {"tools": TOOLS}})
        step = Session.script.pop(0)
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return step(rid)
        return Resp({"jsonrpc": "2.0", "id": rid, "result": step})

    def close(self):
        self.closed = True


def client(script):
    Session.made, Session.script = [], list(script)
    mcp_client.requests.Session = Session
    c = mcp_client.McpClient("https://mcp.invalid", "tok")
    c._clock = Clock()
    return c


def calls(session) -> int:
    return sum(1 for m, _ in session.posts if m == "tools/call")


# ---------------- 1. MCP ----------------

def test_timeouts_split():
    c = client([OK_PAYMENT])
    c.call_tool("get_payment", {"id": "p-1"})
    assert {t for _, t in Session.made[0].posts} == {(5, 30)}


def test_idle_reconnects_before_call():
    c = client([OK_PAYMENT, OK_PAYMENT, OK_PAYMENT])
    c.call_tool("get_payment", {"id": "p-1"})
    old = Session.made[0]
    c._clock.t += 4 * 60                                             # 4 мин — то же соединение
    c.call_tool("get_payment", {"id": "p-1"})
    assert len(Session.made) == 1 and calls(old) == 2
    c._clock.t += 40 * 60                                            # 40 мин простоя (живой случай)
    old.dead = True                                                  # старое соединение «мёртвое» — зависло бы
    assert c.call_tool("create_payment", {})["id"] == "p-1"
    new = Session.made[1]
    assert old.closed and [m for m, _ in new.posts][:3] == ["initialize", "notifications/initialized", "tools/list"]
    assert calls(new) == 1                                           # один вызов, без повторов


def test_create_read_timeout_not_repeated():
    c = client([OK_PAYMENT, requests.ReadTimeout("Read timed out. (read timeout=30)"), OK_PAYMENT])
    c.call_tool("get_payment", {"id": "p-1"})
    try:
        c.call_tool("create_payment", {})
        raise AssertionError("ждали неизвестный исход")
    except mcp_client.McpUnknownOutcome as e:
        assert "неизвестный исход" in str(e)
    assert sum(calls(s) for s in Session.made) == 2 and Session.script == [OK_PAYMENT]   # create_* — один раз


def slow_sse(clock):
    """SSE-поток: только keep-alive, каждые 10 с, ответа нет — общий дедлайн 45 с должен оборвать."""
    def respond(rid):
        return Resp(sse_lines=[": ping"] * 100, on_line=lambda: setattr(clock, "t", clock.t + 10))
    return respond


def test_deadline_create_unknown_get_retried():
    c = client([])
    Session.script = [slow_sse(c._clock)]
    try:
        c.call_tool("create_payment", {})
        raise AssertionError("ждали неизвестный исход")
    except mcp_client.McpUnknownOutcome:
        pass
    assert sum(calls(s) for s in Session.made) == 1
    Session.script = [slow_sse(c._clock), OK_PAYMENT]
    assert c.call_tool("get_payment", {"id": "p-1"})["id"] == "p-1"   # get_* — повтор с переподключением
    assert Session.script == [] and Session.made[-1].posts[0][0] == "initialize"


# ---------------- 2. Telegram ----------------

class TgSession:
    def __init__(self, script):
        self.script, self.posts = list(script), []

    def post(self, url, json=None, timeout=None):
        self.posts.append((url.rsplit("/", 1)[-1], timeout))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return Resp(step)


def with_real_tg(script):
    fake, sleeps = TgSession(script), []
    saved = tg.call, tg._session, tg._sleep
    tg.call, tg._session, tg._sleep = REAL_TG_CALL, fake, sleeps.append
    return fake, sleeps, saved


def restore(saved):
    tg.call, tg._session, tg._sleep = saved


def test_tg_send_retries_once_after_timeout():
    fake, sleeps, saved = with_real_tg([requests.ReadTimeout("Read timed out. (read timeout=15)"),
                                        {"ok": True, "result": {"message_id": 7}}])
    try:
        assert tg.send(1, "Счёт")["message_id"] == 7
    finally:
        restore(saved)
    assert [m for m, _ in fake.posts] == ["sendMessage", "sendMessage"] and sleeps == [2]
    assert {t for _, t in fake.posts} == {15}


def test_tg_no_retry_for_api_errors_and_get_updates():
    fake, sleeps, saved = with_real_tg([{"ok": False, "error_code": 403, "description": "Forbidden"},
                                        requests.ConnectionError("reset"),
                                        requests.ConnectTimeout("connect"), requests.ConnectTimeout("connect")])
    try:
        for action in (lambda: tg.send(1, "x"), lambda: tg.get_updates(None), lambda: tg.send(1, "y")):
            try:
                action()
                raise AssertionError("ждали TelegramError")
            except tg.TelegramError:
                pass
    finally:
        restore(saved)
    # 403 — один запрос; getUpdates — без повтора; sendMessage с двумя сбоями — два запроса и ошибка.
    assert [m for m, _ in fake.posts] == ["sendMessage", "getUpdates", "sendMessage", "sendMessage"]
    assert sleeps == [2]


# ---------------- 3. «Дослать» ----------------

def test_resend_only_undelivered_without_new_payments():
    sid, ids, bill_id = tp.setup_demo()
    tp.fake_tg.fail_for = {tp.A}                                      # Анне (Лёша, Маша) не дошло
    payments_ui.dispatch_bill(bill_id, tp.COACH)
    summary = tp.fake_tg.to(tp.COACH)[-1]
    assert "Не смог написать в личку: Анна" in summary["text"], summary["text"]
    button = summary["reply_markup"]["inline_keyboard"][0][0]
    assert button == {"text": "🔁 Дослать", "callback_data": f"b:{bill_id}:retry"}
    assert payments_ui.undelivered_parents(bill_id) == {tp.A}
    created = len(tp.mcp.created)
    pays = db.one("SELECT count(*) n FROM payments WHERE kind = 'bill' AND ref_id = ?", (bill_id,))["n"]

    tp.fake_tg.fail_for = set()
    tp.fake_tg.sent.clear()
    payments_ui.dispatch_bill(bill_id, tp.COACH, retry=True)
    assert len(tp.mcp.created) == created                            # новых платежей в ЮKassa нет
    assert db.one("SELECT count(*) n FROM payments WHERE kind = 'bill' AND ref_id = ?", (bill_id,))["n"] == pays
    to_anna = tp.fake_tg.to(tp.A)
    assert len(to_anna) == 1 and "Лёша" in to_anna[0]["text"] and "Маша" in to_anna[0]["text"]
    urls = {b["url"] for row in to_anna[0]["reply_markup"]["inline_keyboard"] for b in row}
    assert urls == {tp.pay_row(bill_id, ids[n])["url"] for n in ("Лёша", "Маша")}   # те же ссылки
    # Борису счёт уже дошёл — второй раз не пишем (повторная просьба о телефоне для Вани — как раньше).
    assert not [p for p in tp.fake_tg.to(tp.B) if p["text"].startswith("Счёт")], tp.fake_tg.to(tp.B)
    assert payments_ui.undelivered_parents(bill_id) == set()
    text = tp.fake_tg.to(tp.COACH)[-1]
    assert text["text"].startswith("Счёт за декабрь дослан: писем родителям 1") and "Не смог написать" not in text["text"]
    labels = [b["text"] for row in (text.get("reply_markup") or {}).get("inline_keyboard", []) for b in row]
    assert "🔁 Дослать" not in labels, labels                         # всем дошло; ссылки без телефона — как раньше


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
            traceback.print_exc(limit=5)
    print(f"\n{len(tests) - failed}/{len(tests)} прошло")
    sys.exit(1 if failed else 0)
