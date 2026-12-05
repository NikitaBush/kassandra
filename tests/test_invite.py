"""Тесты защиты ссылки-приглашения: второй родитель — только после ✅ тренера. Без сети.

    python tests/test_invite.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_payments as tp  # noqa: E402  (временная БД, заглушки MCP/Telegram)

import actions  # noqa: E402
import agent  # noqa: E402
import callbacks  # noqa: E402
import commands  # noqa: E402
import db  # noqa: E402
import main  # noqa: E402
import onboarding  # noqa: E402
import section  # noqa: E402

COACH = tp.COACH
MOM = {"id": 701, "first_name": "Анна", "last_name": "Иванова"}
STRANGER = {"id": 702, "first_name": "Пётр", "last_name": "Сидоров", "username": "petr_s"}
_ids = iter(range(70_000, 10**9))


def new_section():
    """Секция без родителей и ссылка-приглашение на Машу. → (sec, member_id, code)."""
    tp.setup_demo()                                   # заглушки Telegram/MCP
    tp._chat[0] -= 1
    sid, _ = section.setup(tp._chat[0], COACH, section.parse_setup("Плавание; Вт 18:00; 700; per_session"))
    section.set_kids(sid, COACH, section.parse_kids("Маша", section.schedule(sid)))
    mid = section.members(sid)[0]["id"]
    code = f"t{next(_ids)}"
    db.run("INSERT INTO invites (code, member_id) VALUES (?, ?)", (code, mid))
    return db.one("SELECT * FROM sections WHERE id = ?", (sid,)), mid, code


def press(user: dict, data: str, chat_id: int | None = None) -> None:
    tp.fake_tg.sent.clear()
    callbacks.handle({"id": "cq", "from": user, "data": data,
                      "message": {"message_id": next(_ids), "chat": {"id": chat_id or user["id"]}, "text": "?"}})


def edits() -> list[str]:
    return [p["text"] for m, p in tp.fake_tg.sent if m == "editMessageText"]


def sent_to(chat_id: int) -> list[str]:
    return [p["text"] for m, p in tp.fake_tg.sent if m == "sendMessage" and p.get("chat_id") == chat_id]


def answers() -> list[str]:
    return [p.get("text") for m, p in tp.fake_tg.sent if m == "answerCallbackQuery"]


def guardians(mid: int) -> set:
    return {r["tg_id"] for r in db.q("SELECT tg_id FROM guardians WHERE member_id = ?", (mid,))}


def guardian_proposal(sid: int):
    return db.one("SELECT * FROM proposals WHERE section_id = ? AND kind = 'guardian' ORDER BY id DESC", (sid,))


def test_first_parent_linked_at_once():
    sec, mid, code = new_section()
    press(MOM, f"i:{code}:y")
    assert guardians(mid) == {MOM["id"]}
    assert edits() and edits()[0].startswith("✓ Привязал: Маша, секция «Плавание»"), edits()
    assert not sent_to(COACH) and guardian_proposal(sec["id"]) is None


def second_parent_requests():
    sec, mid, code = new_section()
    press(MOM, f"i:{code}:y")
    press(STRANGER, f"i:{code}:y")
    return sec, mid, code


def test_second_parent_goes_to_coach():
    sec, mid, code = second_parent_requests()
    assert guardians(mid) == {MOM["id"]}                                          # не привязан
    assert edits() == ["Отправил запрос тренеру — привяжу после подтверждения"], edits()
    to_coach = [p for m, p in tp.fake_tg.sent if m == "sendMessage" and p["chat_id"] == COACH]
    assert to_coach[0]["text"] == ("🔐 Пётр Сидоров (@petr_s) хочет привязаться к ребёнку Маша. "
                                   "Уже привязан: Анна Иванова. Привязать?"), to_coach[0]["text"]
    pid = guardian_proposal(sec["id"])["id"]
    assert [b["callback_data"] for b in to_coach[0]["reply_markup"]["inline_keyboard"][0]] == [f"k:{pid}:y", f"k:{pid}:n"]
    # Повторное «Да» — второй запрос тренеру не уходит.
    press(STRANGER, f"i:{code}:y")
    assert not sent_to(COACH) and answers() == ["Запрос уже у тренера"]
    # В /agent запрос виден понятным текстом.
    assert agent.describe(guardian_proposal(sec["id"])).startswith("🔐 Пётр Сидоров")


def test_coach_approves():
    sec, mid, code = second_parent_requests()
    pid = guardian_proposal(sec["id"])["id"]
    press(STRANGER, f"k:{pid}:y", chat_id=COACH)                                 # чужой не может нажать за тренера
    assert answers() == ["Подтверждает только тренер секции"] and guardians(mid) == {MOM["id"]}
    press({"id": COACH}, f"k:{pid}:y")
    assert guardians(mid) == {MOM["id"], STRANGER["id"]}
    texts = sent_to(STRANGER["id"])
    assert texts[0].startswith("✓ Привязал: Маша, секция «Плавание»") and texts[1] == onboarding.PHONE_TEXT, texts
    assert edits()[-1].endswith("✅ Привязал.")
    assert db.one("SELECT 1 FROM audit_log WHERE action = 'guardian_linked' AND actor_tg_id = ? "
                  "AND json_extract(details, '$.tg_id') = ?", (COACH, STRANGER["id"]))
    press({"id": COACH}, f"k:{pid}:y")                                          # повторное нажатие
    assert answers() == ["Уже обработано"] and not sent_to(STRANGER["id"])
    press({"id": COACH}, f"k:{pid}:n")
    assert answers() == ["Уже обработано"] and STRANGER["id"] in guardians(mid)


def test_coach_rejects():
    sec, mid, code = second_parent_requests()
    pid = guardian_proposal(sec["id"])["id"]
    press({"id": COACH}, f"k:{pid}:n")
    assert guardians(mid) == {MOM["id"]}
    assert sent_to(STRANGER["id"]) == ["Тренер не подтвердил привязку"]
    assert edits()[-1].endswith("✏️ Не привязал.")
    press({"id": COACH}, f"k:{pid}:y")
    assert answers() == ["Уже обработано"] and guardians(mid) == {MOM["id"]}
    # Снова по ссылке — новый запрос тренеру не создаётся.
    press(STRANGER, f"i:{code}:y")
    assert edits() == ["Тренер не подтвердил привязку"] and not sent_to(COACH)


def test_coach_self_link_and_demo_unchanged():
    sec, mid, code = new_section()
    press(MOM, f"i:{code}:y")
    press({"id": COACH, "first_name": "Тренер"}, f"i:{code}:y")                # тренер сам себе — сразу
    assert COACH in guardians(mid) and guardian_proposal(sec["id"]) is None
    # /demo: пользователь — тренер и родитель всех детей, ничего не спрашиваем.
    jury = {"id": 4343, "first_name": "Жюри"}
    import ratelimit
    ratelimit.DEMO_RESET._hits.clear()
    n = next(_ids)
    tp.fake_tg.sent.clear()
    main.dispatch({"update_id": n, "message": {"message_id": n, "chat": {"id": 4343, "type": "private"},
                                               "from": jury, "text": "/demo"}})
    demo_sec = section.by_chat(4343)
    kids = section.members(demo_sec["id"])
    assert len(kids) == 4 and all(guardians(k["id"]) == {4343} for k in kids)
    assert not db.q("SELECT 1 FROM proposals WHERE section_id = ? AND kind = 'guardian'", (demo_sec["id"],))
    assert not [t for t in sent_to(4343) if t.startswith("🔐")]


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
