"""Обычные (не командные) текстовые сообщения.

Личка: номер телефона текстом (onboarding).
Группа с настроенной секцией: фильтр → LLM в отдельном потоке (polling не ждёт) → actions.
Пока LLM думает — «печатает…» в группе. Каждый ответ LLM — в llm_log, без текста сообщения.
"""
import logging
import threading

import actions
import db
import llm_parse
import onboarding
import ratelimit
import section
import tg

log = logging.getLogger(__name__)

_slots = threading.BoundedSemaphore(4)   # не больше 4 разборов одновременно
TYPING_EVERY = 4                         # «печатает…» живёт ~5 с


def handle(message: dict) -> None:
    chat = message["chat"]
    if chat.get("type") == "private":
        import demo_ui  # здесь: demo_ui сам вызывает messages.handle
        if demo_ui.handle_keyboard(message):          # нижняя клавиатура демо: «1️⃣ Пропуск Маши» → шаг 1
            return
        if onboarding.handle_phone_text(message):
            return
        # Личка разбирается только в демо-секции (/demo): там она — «чат секции».
        if section.by_chat(chat["id"]) is None:
            return
    if message.get("from", {}).get("is_bot"):
        return
    sec = section.by_chat(chat["id"])
    if sec is None or not llm_parse.prefilter(message.get("text", "")):
        return
    user_id = message.get("from", {}).get("id")
    if not ratelimit.PARSE_MINUTE.hit(user_id):        # 6 сообщений в минуту на человека — дальше молча
        log.info("Разбор: лимит %d/мин для %s — сообщение %s пропущено",
                 ratelimit.PARSE_MINUTE.limit, user_id, message.get("message_id"))
        return
    threading.Thread(target=_work, args=(message, sec), daemon=True, name=f"parse-{message['message_id']}").start()


def _typing(chat_id: int, stop: threading.Event) -> None:
    while not stop.is_set():
        try:
            tg.typing(chat_id)
        except tg.TelegramError as e:
            log.debug("typing: %s", e)
        stop.wait(TYPING_EVERY)


def _work(message: dict, sec) -> None:
    chat_id, msg_id = message["chat"]["id"], message.get("message_id")
    stop = threading.Event()
    try:
        with _slots:
            threading.Thread(target=_typing, args=(chat_id, stop), daemon=True).start()
            ctx = actions.build_ctx(sec["id"], message["from"])
            try:
                parsed, raw, latency = llm_parse.understand(message.get("text", ""), ctx)
            except llm_parse.LLMError as e:
                db.run("INSERT INTO llm_log (chat_id, tg_msg_id, raw_json, action, latency_ms) VALUES (?, ?, ?, ?, ?)",
                       (chat_id, msg_id, None, "error", None))
                stop.set()
                actions.llm_failed(sec, message, ctx, str(e))
                return
            result = llm_parse.resolve(parsed, ctx, message.get("text", ""))
            db.run("INSERT INTO llm_log (chat_id, tg_msg_id, raw_json, action, latency_ms) VALUES (?, ?, ?, ?, ?)",
                   (chat_id, msg_id, raw, result.action, latency))
            log.info("Сообщение %s: %s → %s (%d мс)", msg_id, parsed["type"], result.action, latency)
            stop.set()
            actions.execute(result, parsed, sec, message, ctx)
    except Exception:
        log.exception("Ошибка разбора сообщения %s", msg_id)
    finally:
        stop.set()
