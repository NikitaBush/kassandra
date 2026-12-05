"""Демо одной командой (страховка на защиту): те же функции, что у /setup и /kids.

    python seed_demo.py <chat_id группы> <tg_id тренера>           — создать или обновить демо-секцию
    python seed_demo.py --reset <chat_id группы> <tg_id тренера>   — очистить демо перед прогоном

Повторный запуск обновляет секцию, дублей не создаёт. Печатает сводку и ссылки-приглашения.

--reset удаляет у секции пропуски, отмены, счета, платежи (с возвратами), сохранённые карты, сборы и ожидающие вопросы бота и возвращает демо-настройки
(500 ₽ за занятие, Пн/Ср/Пт 17:00, дни детей, правила пропусков). Детей, родителей и телефоны оставляет.
После него декабрь чистый: Лёша 4 500 ₽ (с одним пропуском — 4 000 ₽), остальные по 6 500 ₽.
"""
import sys

import billing
import config
import db
import fmt
import section
import tg

DEMO_SETUP = "Футбол 2016; Пн Ср Пт 17:00; 500; per_session"
DEMO_KIDS = "Лёша:Пн,Ср; Маша; Петя; Ваня"
DEMO_MONTH = "2026-12"


def _check_owner(chat_id: int, owner_tg_id: int):
    existing = section.by_chat(chat_id)
    if existing is not None and existing["owner_tg_id"] != owner_tg_id:
        raise SystemExit(f"Секция в чате {chat_id} принадлежит другому тренеру ({existing['owner_tg_id']}).")
    return existing


def seed(chat_id: int, owner_tg_id: int, setup: str = DEMO_SETUP, kids: str = DEMO_KIDS) -> int:
    db.init()
    _check_owner(chat_id, owner_tg_id)
    section_id, _ = section.setup(chat_id, owner_tg_id, section.parse_setup(setup))
    section.set_kids(section_id, owner_tg_id, section.parse_kids(kids, section.schedule(section_id)))
    return section_id


def reset(chat_id: int, owner_tg_id: int, setup: str = DEMO_SETUP, kids: str = DEMO_KIDS) -> dict:
    """Чистит рабочие данные демо-секции. → сколько строк удалено по таблицам."""
    db.init()
    sec = _check_owner(chat_id, owner_tg_id)
    if sec is None:
        raise SystemExit(f"В чате {chat_id} секции нет — сначала: python seed_demo.py {chat_id} {owner_tg_id}")
    sid = sec["id"]
    members = "SELECT id FROM members WHERE section_id = ?"
    payments = f"SELECT id FROM payments WHERE member_id IN ({members})"
    bills = "SELECT id FROM bills WHERE section_id = ?"
    with db.transaction():
        counts = {
            "refunds": db.run(f"DELETE FROM refunds WHERE payment_id IN ({payments})", (sid,)),
            "payments": db.run(f"DELETE FROM payments WHERE member_id IN ({members})", (sid,)),
            "saved_methods": db.run(f"DELETE FROM saved_methods WHERE member_id IN ({members})", (sid,)),
            "absences": db.run(f"DELETE FROM absences WHERE member_id IN ({members})", (sid,)),
            "cancellations": db.run("DELETE FROM cancellations WHERE section_id = ?", (sid,)),
            "proposals": db.run("DELETE FROM proposals WHERE section_id = ?", (sid,)),
            "collections": db.run("DELETE FROM collections WHERE section_id = ?", (sid,)),
        }
        # Утверждённые счета заморожены триггером — для сброса демо сначала возвращаем их в черновик.
        db.run("UPDATE bills SET status = 'draft' WHERE section_id = ?", (sid,))
        counts["bill_lines"] = db.run(f"DELETE FROM bill_lines WHERE bill_id IN ({bills})", (sid,))
        counts["bills"] = db.run("DELETE FROM bills WHERE section_id = ?", (sid,))
        db.run("UPDATE sections SET skip_warned = 1, skip_unwarned = 0 WHERE id = ?", (sid,))
        db.audit("demo_reset", sid, owner_tg_id, counts)
    seed(chat_id, owner_tg_id, setup, kids)   # вернуть демо-настройки: цена, расписание, дни детей
    return counts


def _print_month(section_id: int) -> None:
    lines, problems = billing.calc_month(section_id, DEMO_MONTH)
    print(f"\nРасчёт {DEMO_MONTH} сейчас:")
    for ln in lines:
        print(f"  {ln['name']}: {ln['sessions']} зан., пропусков {ln['skips']} → {fmt.rub(ln['amount_kop'])}")
    for p in problems:
        print(f"  ⚠️ {p}")


def _ids(args: list[str]) -> tuple[int, int]:
    if len(args) != 2:
        raise SystemExit(__doc__)
    try:
        return int(args[0]), int(args[1])
    except ValueError:
        raise SystemExit("chat_id и tg_id — числа (у группы chat_id отрицательный).\n" + __doc__)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    args = sys.argv[1:]
    if args and args[0] == "--reset":
        chat_id, owner_tg_id = _ids(args[1:])
        counts = reset(chat_id, owner_tg_id)
        print("Удалено: " + ", ".join(f"{k} {v}" for k, v in counts.items()))
        print("Дети, родители и телефоны — на месте.")
        _print_month(section.by_chat(chat_id)["id"])
        return
    chat_id, owner_tg_id = _ids(args)
    section_id = seed(chat_id, owner_tg_id)
    print(section.summary(section_id))
    codes = section.invite_codes(section_id, owner_tg_id)
    bot = ""
    if config.TG_TOKEN:
        try:
            bot = tg.get_me().get("username", "")
        except tg.TelegramError as e:
            print(f"(getMe не ответил: {e})")
    print("\nПриглашения:")
    for name, code in codes:
        print(f"  {name}: {section.invite_link(bot, code) if bot else 'start=i' + code}")


if __name__ == "__main__":
    main()
