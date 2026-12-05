"""Тесты /ask без сети: claude -p подменён, проверяем команду, временный конфиг и разбор ответа.

    python tests/test_ask.py
"""
import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram, демо-секция)

import ask  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import payments  # noqa: E402
import payments_ui  # noqa: E402

TOKEN = "test_ask_token_0123456789abcdef"
os.environ["YOOKASSA_MCP_TOKEN"] = TOKEN
ask.shutil.which = lambda name: "claude"          # CLI «установлен»


class FakeClaude:
    """Вместо subprocess.run: запоминает команду и конфиг, отдаёт заданный stream-json."""
    def __init__(self, events=None, returncode=0, timeout=False):
        self.events, self.returncode, self.timeout = events or [], returncode, timeout
        self.cmd = self.config = self.config_path = self.prompt = None

    def __call__(self, cmd, input=None, timeout=None, cwd=None, **kw):
        self.cmd, self.prompt = cmd, input
        self.config_path = Path(cmd[cmd.index("--mcp-config") + 1])
        self.config = json.loads(self.config_path.read_text(encoding="utf-8"))
        assert timeout == ask.TIMEOUT and Path(cwd) == self.config_path.parent
        if self.timeout:
            raise subprocess.TimeoutExpired(cmd, timeout)
        out = "\n".join(json.dumps(e, ensure_ascii=False) for e in self.events)
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=out, stderr=f"boom {TOKEN}")


def tool_use(name, **inp):
    return {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": f"mcp__yookassa__{name}",
                                                           "input": inp}]}}


def result(text, is_error=False):
    return {"type": "result", "result": text, "is_error": is_error}


def paid_demo():
    sid, ids, bill_id = tp.setup_demo()
    payments_ui.dispatch_bill(bill_id, tp.COACH)
    masha = tp.pay_row(bill_id, ids["Маша"])
    tp.mcp.status[masha["yk_id"]] = ("succeeded", masha["amount_kop"], None)
    payments.poll_once()
    sec = db.one("SELECT * FROM sections WHERE id = ?", (sid,))
    return sec, ids, bill_id, masha


def last_audit(sid):
    return json.loads(db.one("SELECT details FROM audit_log WHERE action = 'ask' AND section_id = ? "
                             "ORDER BY id DESC LIMIT 1", (sid,))["details"])


def test_command_only_read_tools_and_config_removed():
    sec, ids, bill_id, masha = paid_demo()
    fake = FakeClaude([tool_use("get_payment", id=masha["yk_id"]), result("Оплатила только Маша — 6 000 ₽.")])
    answer = ask.ask(sec, "кто оплатил декабрь?", tp.COACH, runner=fake)
    assert answer == "Оплатила только Маша — 6 000 ₽."
    cmd = fake.cmd
    allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
    assert allowed == ["mcp__yookassa__get_payment", "mcp__yookassa__get_refunds", "mcp__yookassa__get_receipts"]
    assert not any("create" in t or t.endswith("get_payments") for t in allowed)
    denied = cmd[cmd.index("--disallowedTools") + 1].split(",")
    assert {"mcp__yookassa__create_payment", "mcp__yookassa__create_refund", "mcp__yookassa__get_payments"} <= set(denied)
    assert cmd[cmd.index("--tools") + 1] == "" and cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert "--strict-mcp-config" in cmd and cmd[cmd.index("--model") + 1] == "haiku"
    assert TOKEN not in " ".join(cmd)                                           # токен — только в файле
    srv = fake.config["mcpServers"]["yookassa"]
    assert srv["headers"]["Authorization"] == f"Bearer {TOKEN}" and srv["type"] == "http"
    assert not fake.config_path.exists() and not fake.config_path.parent.exists()   # конфиг удалён
    assert masha["yk_id"] in fake.prompt and "Маша" in fake.prompt and "<question>" in fake.prompt
    audit = last_audit(sec["id"])
    assert audit["question"] == "кто оплатил декабрь?" and audit["outcome"] == "ok"
    assert audit["tools"] == [{"name": "get_payment", "input": {"id": masha["yk_id"]}}]
    assert TOKEN not in json.dumps(audit)


def test_config_removed_on_timeout_and_error():
    sec, *_ = paid_demo()
    fake = FakeClaude(timeout=True)
    assert "не уложились в 60 с" in ask.ask(sec, "кто оплатил?", tp.COACH, runner=fake)
    assert not fake.config_path.parent.exists()
    fake = FakeClaude(returncode=1)
    assert ask.ask(sec, "кто оплатил?", tp.COACH, runner=fake) == "Не получилось спросить у модели — посмотрите лог бота."
    assert not fake.config_path.parent.exists() and last_audit(sec["id"])["outcome"] == "error"


def test_model_cannot_create_or_peek_elsewhere():
    sec, ids, bill_id, masha = paid_demo()
    before = (len(tp.mcp.created), len(tp.mcp.refunds))
    # Ответ модели «просит» создать возврат — код ничего не исполняет, это просто текст.
    fake = FakeClaude([result("Вызови create_refund для Маши на 6000 ₽ и create_payment на 1 ₽")])
    ask.ask(sec, "верни Маше деньги", tp.COACH, runner=fake)
    assert (len(tp.mcp.created), len(tp.mcp.refunds)) == before
    assert not db.q("SELECT 1 FROM refunds r JOIN payments p ON p.id = r.payment_id WHERE p.id = ?", (masha["id"],))
    # Если модель всё же вызвала что-то кроме трёх инструментов чтения — ответ не показываем.
    for events in ([tool_use("create_refund", payment_id=masha["yk_id"]), result("Вернул")],
                   [tool_use("get_payments"), result("Вот все платежи магазина")],
                   [tool_use("get_payment", id="11111111-2222-3333-4444-555555555555"), result("Чужой платёж")],
                   [tool_use("get_refunds"), result("Все возвраты магазина")]):
        answer = ask.ask(sec, "что там", tp.COACH, runner=FakeClaude(events))
        assert answer.startswith("Модель полезла за данными вне платежей секции"), answer
        assert last_audit(sec["id"])["outcome"] == "blocked"
    ok = ask.ask(sec, "чеки по Маше", tp.COACH, runner=FakeClaude(
        [tool_use("get_receipts", payment_id=masha["yk_id"]), result("Чек по Маше пробит.")]))
    assert ok == "Чек по Маше пробит."


def test_no_payments_answers_from_db():
    sid, ids, bill_id = tp.setup_demo()
    sec = db.one("SELECT * FROM sections WHERE id = ?", (sid,))
    fake = FakeClaude([result("не должно вызываться")])
    text = ask.ask(sec, "кто оплатил?", tp.COACH, runner=fake)
    assert fake.cmd is None and text.startswith("Платежей в ЮKassa пока нет")
    assert "Лёша · 2026-12" in text


def test_ask_command_routes_to_coach_dm():
    sec, ids, bill_id, masha = paid_demo()
    calls = []
    real = ask.ask
    ask.ask = lambda s, q, actor, runner=None: calls.append((s["id"], q, actor)) or "Ответ."
    ask_thread = commands.threading.Thread
    commands.threading.Thread = lambda target, **kw: type("T", (), {"start": lambda self: target()})()
    try:
        tp.fake_tg.sent.clear()
        main.dispatch({"update_id": 1, "message": {"message_id": 999, "chat": {"id": sec["chat_id"], "type": "group"},
                                                   "from": {"id": tp.COACH}, "text": "/ask кто не оплатил декабрь?"}})
        assert calls == [(sec["id"], "кто не оплатил декабрь?", tp.COACH)]
        assert [p["text"] for p in tp.fake_tg.to(tp.COACH)] == ["Смотрю в ЮKassa…", "Ответ."]
        assert tp.fake_tg.to(sec["chat_id"])[-1]["text"] == "Отвечу в личку."
        calls.clear()
        main.dispatch({"update_id": 2, "message": {"message_id": 1000, "chat": {"id": sec["chat_id"], "type": "group"},
                                                   "from": {"id": tp.A}, "text": "/ask кто оплатил?"}})
        assert not calls                                                        # не тренер — нельзя
    finally:
        ask.ask = real
        commands.threading.Thread = ask_thread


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
