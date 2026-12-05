"""Правки перед защитой: /start для жюри, клавиатура демо по эмодзи, запасной разбор шагов демо без LLM.

    python tests/test_defense.py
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
import commands  # noqa: E402
import db  # noqa: E402
import demo  # noqa: E402
import demo_ui  # noqa: E402,F401
import llm_parse  # noqa: E402
import main  # noqa: E402
import messages  # noqa: E402
import ratelimit  # noqa: E402
import section  # noqa: E402

JURY = {"id": 7171, "first_name": "Жюри"}
_ids = iter(range(90_000, 10**9))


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


def sent(chat_id: int) -> list[dict]:
    return [p for m, p in tp.fake_tg.sent if m == "sendMessage" and p.get("chat_id") == chat_id]


def start_demo() -> int:
    tp.setup_demo()
    ratelimit.DEMO_RESET._hits.clear()
    ratelimit.PARSE_MINUTE._hits.clear()
    say("/demo")
    tp.fake_tg.sent.clear()
    return section.by_chat(JURY["id"])["id"]


# ---------------- 1. /start ----------------

def test_start_demo_deep_link():
    tp.setup_demo()
    ratelimit.DEMO_RESET._hits.clear()
    tp.fake_tg.sent.clear()
    say("/start demo")
    assert sent(JURY["id"])[0]["text"].startswith("Демо-секция готова")
    assert demo.is_demo(section.by_chat(JURY["id"]))
    tp.fake_tg.sent.clear()
    say("/start demo")                                                     # лимит DEMO_RESET тот же
    assert sent(JURY["id"])[0]["text"].startswith("Демо только что сброшено — повторить можно через")


def test_start_plain_and_invite():
    tp.setup_demo()
    other = {"id": 7272, "first_name": "Гость"}
    tp.fake_tg.sent.clear()
    say("/start", user=other)
    text = sent(other["id"])[0]["text"]
    assert text.splitlines()[0] == "Попробовать за 2 минуты: /demo — личная демо-секция, ничего настраивать не надо."
    assert "Здравствуйте! Я Кассандра" in text and not section.by_chat(other["id"])
    tp.fake_tg.sent.clear()
    say("/start inosuchcode", user=other)                                   # i<код> — в приглашение, как раньше
    assert sent(other["id"])[0]["text"].startswith("Ссылка-приглашение не найдена")
    assert not section.by_chat(other["id"])


# ---------------- 2. клавиатура по эмодзи ----------------

def test_keyboard_by_emoji_old_date_works():
    steps = [t for _, t in demo.steps()]
    assert demo.keyboard_text("3️⃣ Отмена Пн 30 ноя") == steps[2]           # подпись со вчерашней датой
    assert demo.keyboard_text("4️⃣ Июнь: автоплатёж") == steps[3]
    for i, label in enumerate(("1️⃣ Пропуск Маши", "2️⃣ Счёт за май", "5️⃣ x", "6️⃣ Итоги месяца")):
        assert demo.keyboard_text(label) == steps[(0, 1, 4, 5)[i]], label
    assert demo.keyboard_text("🔄 Начать заново") == "/demo" and demo.keyboard_text("❓ Помощь") == "/help"
    for text in ("Маши в среду не будет", "/bill", "", "7️⃣ что-то", "1 Пропуск", "Привет 1️⃣"):
        assert demo.keyboard_text(text) is None, text
    # Насквозь: старая подпись в демо → шаг 3 на сегодня.
    start_demo()
    llm_parse.call_llm = lambda s, u: json.dumps({"type": "other"})
    say("3️⃣ Отмена Пн 30 ноя")
    assert sent(JURY["id"])[0]["text"] == f"<i>👉 {steps[2]}</i>"


# ---------------- 3. запасной разбор без LLM ----------------

def masha_golden(sid: int) -> dict:
    masha = next(m["id"] for m in section.members(sid) if m["name"] == "Маша")
    return {"type": "absence", "children": [{"child_id": masha, "as_written": "Маши"}],
            "dates": [{"kind": "weekday", "weekday": 2}], "range": None, "reason": None, "collection": None,
            "question": None, "confidence": 0.95, "ambiguity": None}


CANCEL_GOLDEN = {"type": "cancellation", "children": [], "dates": [{"kind": "weekday", "weekday": 0}],  # как в живом сбое
                 "range": None, "reason": None, "collection": None, "question": None, "confidence": 0.9,
                 "ambiguity": None}
NOTICE = "ИИ сейчас недоступен — шаг сценария разобран по шаблону."


def llm_down(s, u):
    raise llm_parse.LLMError("claude -p: нет ответа за 30 с")


def run_step(step: int, llm) -> tuple[list[str], list]:
    """Свежее демо → текст шага → (ответы бота без кнопок-id, записи в БД)."""
    sid = start_demo()
    llm_parse.call_llm = llm(sid) if llm is not llm_down else llm_down
    text = demo.steps()[step - 1][1]
    say(text)
    out = [p["text"] for p in sent(JURY["id"])]
    absences = db.q("SELECT m.name, a.day FROM absences a JOIN members m ON m.id = a.member_id "
                    "WHERE m.section_id = ? ORDER BY a.day", (sid,))
    props = db.q("SELECT kind, ref FROM proposals WHERE section_id = ? AND status = 'proposed'", (sid,))
    last = db.one("SELECT action, raw_json FROM llm_log ORDER BY id DESC LIMIT 1")
    return out, [tuple(r) for r in absences], [(r["kind"], json.loads(r["ref"])) for r in props], last


def test_fallback_step1_same_as_model():
    with_model, abs_m, props_m, log_m = run_step(1, lambda sid: lambda s, u: json.dumps(masha_golden(sid)))
    no_llm, abs_f, props_f, log_f = run_step(1, llm_down)
    assert no_llm[0] == NOTICE and no_llm[1:] == with_model, (no_llm, with_model)
    assert [d for _, d in abs_f] == [d for _, d in abs_m] and any(n == "Маша" for n, _ in abs_f)
    assert log_f["action"] == "fallback" and json.loads(log_f["raw_json"])["type"] == "absence"
    assert log_m["action"] != "fallback"


def test_fallback_step3_same_as_model():
    with_model, _, props_m, _ = run_step(3, lambda sid: lambda s, u: json.dumps(CANCEL_GOLDEN))
    no_llm, _, props_f, log_f = run_step(3, llm_down)
    assert no_llm[0] == NOTICE and no_llm[1:] == with_model, (no_llm, with_model)
    assert props_m and [(k, p["cancel_days"]) for k, p in props_f] == [(k, p["cancel_days"]) for k, p in props_m]
    mon, _ = demo.step_dates()
    assert props_f[0][1]["cancel_days"] == [mon.isoformat()]                  # тот же понедельник, что в сценарии
    assert log_f["action"] == "fallback"


def test_no_fallback_for_other_text_or_not_demo():
    # Демо, но текст не шаг сценария → как раньше: llm_failed (тренеру «Не смог разобрать»).
    start_demo()
    llm_parse.call_llm = llm_down
    say("Пети завтра не будет")
    out = [p["text"] for p in sent(JURY["id"])]
    assert NOTICE not in out and any("Не смог разобрать сообщение" in t for t in out), out
    assert db.one("SELECT action FROM llm_log ORDER BY id DESC LIMIT 1")["action"] == "error"
    # Обычная группа, ровно текст шага → тоже llm_failed, без шаблона.
    sid, ids, bill_id = tp.setup_demo()
    chat = db.one("SELECT chat_id FROM sections WHERE id = ?", (sid,))["chat_id"]
    ratelimit.PARSE_MINUTE._hits.clear()
    tp.fake_tg.sent.clear()
    say("Маши в среду не будет", user={"id": tp.A, "first_name": "Анна"}, chat_id=chat, chat_type="group")
    assert not [p for m, p in tp.fake_tg.sent if p.get("text") == NOTICE]
    assert any("Не смог разобрать сообщение" in p["text"] for p in tp.fake_tg.to(tp.COACH))
    assert not db.q("SELECT 1 FROM absences a JOIN members m ON m.id = a.member_id "
                    "WHERE m.section_id = ? AND m.name = 'Маша' AND a.day > '2026-12-05'", (sid,))
    assert db.one("SELECT action FROM llm_log ORDER BY id DESC LIMIT 1")["action"] == "error"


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
