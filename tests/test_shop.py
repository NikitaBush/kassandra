"""Тесты /shop без сети: проверка MCP подменена.

    python tests/test_shop.py
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушка Telegram)

import commands  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import mcp_client  # noqa: E402
import section  # noqa: E402

COACH, OTHER = 500, 501
GROUP, GROUP2 = -5000, -5001
SECRET = "live_9f8e7d6c5b4a39281706f5e4d3c2b1a0"
os.environ["CLIENT2_MCP_TOKEN"] = SECRET
os.environ["CLIENT3_MCP_TOKEN"] = SECRET + "x"

probes = []


def fake_probe(token_env):
    probes.append(token_env)
    if token_env == "CLIENT3_MCP_TOKEN":
        raise mcp_client.McpError(f"HTTP 401 от MCP на initialize: bad token {SECRET}x")
    return 11


real_probe = mcp_client.probe          # настоящая — для test_probe_without_network
mcp_client.probe = fake_probe
_mid = [0]


def say(text, chat=GROUP, user=COACH):
    _mid[0] += 1
    tp.fake_tg.sent.clear()
    main.dispatch({"update_id": _mid[0], "message": {"message_id": _mid[0], "chat": {"id": chat, "type": "group"},
                                                     "from": {"id": user, "first_name": "Тренер"}, "text": text}})
    return [p["text"] for m, p in tp.fake_tg.sent if m == "sendMessage"]


def sec():
    return section.by_chat(GROUP)


def no_secret_anywhere():
    blob = " ".join(str(p) for _, p in tp.fake_tg.sent)
    blob += " ".join(r["details"] or "" for r in db.q("SELECT details FROM audit_log"))
    assert SECRET not in blob


def test_bind_shop():
    section.setup(GROUP, COACH, section.parse_setup("Футбол 2016; Пн Ср Пт 17:00; 500"))
    assert sec()["mcp_token_env"] == "YOOKASSA_MCP_TOKEN"
    assert say("/shop 1234567 CLIENT2_MCP_TOKEN") == ["Магазин 1234567 подключён, инструментов MCP: 11"]
    assert probes[-1] == "CLIENT2_MCP_TOKEN"
    s = sec()
    assert s["yk_shop_id"] == "1234567" and s["mcp_token_env"] == "CLIENT2_MCP_TOKEN"
    audit = db.one("SELECT * FROM audit_log WHERE action = 'shop_bound' AND section_id = ?", (s["id"],))
    assert audit["actor_tg_id"] == COACH and '"token_env": "CLIENT2_MCP_TOKEN"' in audit["details"]
    # платежи секции теперь идут с токеном из CLIENT2_MCP_TOKEN
    assert mcp_client.for_section(s["id"])._token == SECRET
    text = say("/section")[0]
    assert "Магазин ЮKassa: 1234567 · токен MCP — переменная CLIENT2_MCP_TOKEN" in text, text
    no_secret_anywhere()
    # повторный /setup магазин не сбрасывает
    say("/setup Футбол 2016; Пн Ср 18:00; 600")
    assert sec()["yk_shop_id"] == "1234567" and sec()["mcp_token_env"] == "CLIENT2_MCP_TOKEN"


def test_only_owner():
    n = len(probes)
    assert say("/shop 7654321 CLIENT2_MCP_TOKEN", user=OTHER) == ["Эту команду может вызвать только тренер секции."]
    assert len(probes) == n and sec()["yk_shop_id"] == "1234567"


def test_errors_do_not_change_section():
    before = (sec()["yk_shop_id"], sec()["mcp_token_env"])
    n = len(probes)
    assert "Формат: /shop" in say("/shop 1234567")[0]
    assert "ShopID — это число" in say("/shop abc CLIENT2_MCP_TOKEN")[0]
    assert "окончанием _MCP_TOKEN" in say("/shop 1234567 TG_TOKEN")[0]                 # чужие секреты — нельзя
    text = say("/shop 1234567 NOPE_MCP_TOKEN")[0]
    assert "Переменной NOPE_MCP_TOKEN нет в окружении бота" in text and "перезапустите" in text
    assert len(probes) == n                                                             # до MCP не дошли
    text = say("/shop 2222222 CLIENT3_MCP_TOKEN")[0]
    assert text.startswith("MCP ЮKassa с токеном из CLIENT3_MCP_TOKEN не ответил: HTTP 401"), text
    assert SECRET not in text and "<TOKEN>" in text                                     # токен вычищен
    assert (sec()["yk_shop_id"], sec()["mcp_token_env"]) == before
    no_secret_anywhere()


def test_token_of_other_coach():
    section.setup(GROUP2, OTHER, section.parse_setup("Хоккей; Вт 18:00; 700"))
    text = say("/shop 1234567 CLIENT2_MCP_TOKEN", chat=GROUP2, user=OTHER)[0]
    assert text == "Переменная CLIENT2_MCP_TOKEN уже привязана к секции другого тренера."
    assert section.by_chat(GROUP2)["mcp_token_env"] == "YOOKASSA_MCP_TOKEN"


def test_pasted_token_is_removed():
    texts = say(f"/shop 1234567 {SECRET}")
    deleted = [p for m, p in tp.fake_tg.sent if m == "deleteMessage"]
    assert deleted and deleted[0]["message_id"] == _mid[0]
    assert texts[0].startswith("Похоже, это сам токен") and SECRET not in texts[0]
    assert sec()["mcp_token_env"] == "CLIENT2_MCP_TOKEN"


def test_probe_without_network():
    """mcp_client.probe: initialize + tools/list новым клиентом, токен в ошибках не светится."""
    real_connect = mcp_client.McpClient.connect
    try:
        def ok(self):
            self.tools = {n: {} for n in (*mcp_client.REQUIRED_TOOLS, "get_refunds", "get_refund")}
        mcp_client.McpClient.connect = ok
        assert real_probe("CLIENT2_MCP_TOKEN") == len(mcp_client.REQUIRED_TOOLS) + 2

        def partial(self):
            self.tools = {"get_payment": {}}
        mcp_client.McpClient.connect = partial
        try:
            real_probe("CLIENT2_MCP_TOKEN")
            raise AssertionError("нет нужных инструментов — должна быть ошибка")
        except mcp_client.McpError as e:
            assert "create_payment" in str(e)

        def denied(self):
            raise mcp_client.McpError(f"HTTP 401 от MCP на initialize: token {self._token} rejected")
        mcp_client.McpClient.connect = denied
        try:
            real_probe("CLIENT2_MCP_TOKEN")
            raise AssertionError("401 — должна быть ошибка")
        except mcp_client.McpError as e:
            assert SECRET not in str(e) and "<TOKEN>" in str(e)
        try:
            real_probe("NOPE_MCP_TOKEN")
            raise AssertionError("нет переменной — должна быть ошибка")
        except mcp_client.McpError as e:
            assert "NOPE_MCP_TOKEN" in str(e)
    finally:
        mcp_client.McpClient.connect = real_connect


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
