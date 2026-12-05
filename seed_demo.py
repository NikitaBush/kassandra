"""Демо одной командой (страховка на защиту): те же функции, что у /setup и /kids.

    python seed_demo.py <chat_id группы> <tg_id тренера>

Повторный запуск обновляет секцию, дублей не создаёт. Печатает сводку и ссылки-приглашения.
"""
import sys

import config
import db
import section
import tg

DEMO_SETUP = "Футбол 2016; Пн Ср Пт 17:00; 500; per_session"
DEMO_KIDS = "Лёша:Пн,Ср; Маша; Петя; Ваня"


def seed(chat_id: int, owner_tg_id: int) -> int:
    db.init()
    existing = section.by_chat(chat_id)
    if existing is not None and existing["owner_tg_id"] != owner_tg_id:
        raise SystemExit(f"Секция в чате {chat_id} принадлежит другому тренеру ({existing['owner_tg_id']}).")
    section_id, _ = section.setup(chat_id, owner_tg_id, section.parse_setup(DEMO_SETUP))
    section.set_kids(section_id, owner_tg_id, section.parse_kids(DEMO_KIDS, section.schedule(section_id)))
    return section_id


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    if len(sys.argv) != 3:
        raise SystemExit(__doc__)
    try:
        chat_id, owner_tg_id = int(sys.argv[1]), int(sys.argv[2])
    except ValueError:
        raise SystemExit("chat_id и tg_id — числа (у группы chat_id отрицательный).\n" + __doc__)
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
