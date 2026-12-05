"""Кассандра: long polling Telegram и раздача апдейтов по обработчикам.

Логики здесь нет: команды — commands.py, кнопки — callbacks.py, текст — messages.py.
Каждый апдейт обрабатывается в try/except: ошибка уходит в лог, бот продолжает работу.
"""
import logging
import time

import callbacks
import commands
import config
import db
import messages
import tg

log = logging.getLogger("kassandra")


def dispatch(update: dict) -> None:
    if "message" in update:
        msg = update["message"]
        if msg.get("text", "").startswith("/") and commands.handle(msg):
            return
        messages.handle(msg)
    elif "callback_query" in update:
        callbacks.handle(update["callback_query"])


def run() -> None:
    offset = None
    while True:
        try:
            updates = tg.get_updates(offset)
        except tg.TelegramError as e:
            log.warning("getUpdates: %s — повтор через 3 с", e)
            time.sleep(3)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                dispatch(update)
            except Exception:
                log.exception("Ошибка в апдейте %s", update.get("update_id"))


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    config.require("TG_TOKEN")
    db.init()
    me = tg.get_me()
    commands.BOT_USERNAME = me.get("username", "")
    log.info("Бот @%s запущен, жду апдейты", commands.BOT_USERNAME)
    try:
        run()
    except KeyboardInterrupt:
        log.info("Остановлен")


if __name__ == "__main__":
    main()
