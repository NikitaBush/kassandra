"""Кассандра: long polling Telegram и раздача апдейтов по обработчикам.

Логики здесь нет: команды — commands.py, кнопки — callbacks.py, текст — messages.py,
контакт родителя — onboarding.py, смена id группы — section.py.
Каждый апдейт обрабатывается в try/except: ошибка уходит в лог, бот продолжает работу.
"""
import logging
import time

import agent_ui
import callbacks
import commands
import config
import db
import demo_ui  # noqa: F401  (кнопки сценария /demo: 'd:')
import messages
import onboarding
import payments_ui
import section
import tg

log = logging.getLogger("kassandra")


def dispatch(update: dict) -> None:
    if "message" in update:
        msg = update["message"]
        if not db.mark_processed(msg["chat"]["id"], msg["message_id"]):
            log.info("Сообщение %s/%s уже обработано — пропускаю", msg["chat"]["id"], msg["message_id"])
            return
        if "migrate_to_chat_id" in msg:
            section.migrate_chat(msg["chat"]["id"], msg["migrate_to_chat_id"])
        elif "contact" in msg:
            onboarding.handle_contact(msg)
        elif msg.get("text", "").startswith("/") and commands.handle(msg):
            return
        elif "text" in msg:
            messages.handle(msg)
    elif "callback_query" in update:
        callbacks.handle(update["callback_query"])


OFFSET_KEY = "tg_offset"


def start_offset() -> int | None:
    """После перезапуска продолжаем с последнего обработанного апдейта, а не с того, что Telegram держит в очереди."""
    saved = db.kv_get(OFFSET_KEY)
    return int(saved) + 1 if saved is not None else None


def run() -> None:
    offset = start_offset()
    if offset is not None:
        log.info("Продолжаю с update_id %d", offset)
    while True:
        try:
            updates = tg.get_updates(offset)
        except tg.TelegramError as e:
            log.warning("%s — повтор через 3 с", e)
            time.sleep(3)
            continue
        for update in updates:
            offset = update["update_id"] + 1
            try:
                dispatch(update)
            except Exception:
                log.exception("Ошибка в апдейте %s", update.get("update_id"))
            db.kv_set(OFFSET_KEY, update["update_id"])


def get_me_with_retry(attempts: int = 5, pause: float = 3) -> dict:
    """getMe при старте: разовый сетевой сбой не должен ронять бота."""
    for attempt in range(1, attempts + 1):
        try:
            return tg.get_me()
        except tg.TelegramError as e:
            if attempt == attempts:
                raise SystemExit(f"Telegram не отвечает после {attempts} попыток: {e}")
            log.warning("%s — попытка %d/%d, повтор через %g с", e, attempt, attempts, pause)
            time.sleep(pause)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    config.require("TG_TOKEN")
    db.init()
    db.run("DELETE FROM processed_messages WHERE at < datetime('now', '-7 days')")   # повторы приходят в пределах суток
    me = get_me_with_retry()
    commands.BOT_USERNAME = me.get("username", "")
    commands.setup_menu()
    log.info("Бот @%s запущен, жду апдейты", commands.BOT_USERNAME)
    payments_ui.start_poller()
    agent_ui.start_scanner()
    try:
        run()
    except KeyboardInterrupt:
        log.info("Остановлен")


if __name__ == "__main__":
    main()
