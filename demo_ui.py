"""Кнопки сценария /demo: 'd:<шаг>'. Нажатие = бот пишет шаг курсивом и обрабатывает его как сообщение
пользователя — теми же commands.handle / messages.handle (с их лимитами и защитами), новых путей нет.
"""
import html
import logging
import time

import callbacks
import commands
import demo
import messages
import section
import tg

log = logging.getLogger(__name__)


@callbacks.on("d")
def on_step(cq: dict, rest: str) -> None:
    user = cq["from"]
    chat_id = (cq.get("message") or {}).get("chat", {}).get("id")
    sec = section.by_chat(chat_id) if chat_id is not None else None
    # Только владелец демо-секции и только в своей личке.
    if not demo.is_demo(sec) or sec["owner_tg_id"] != user["id"] or chat_id != user["id"]:
        tg.answer_callback(cq["id"], "Кнопка работает только в вашей демо-секции — напишите /demo", alert=True)
        return
    all_steps = demo.steps()
    if not rest.isdigit() or not 1 <= int(rest) <= len(all_steps):
        tg.answer_callback(cq["id"], "Кнопка устарела")
        return
    text = all_steps[int(rest) - 1][1]
    tg.answer_callback(cq["id"])
    echo = tg.send(chat_id, f"<i>👉 {html.escape(text)}</i>", html=True)
    # message_id эха — настоящий и уникальный в этом чате: защита от повторной обработки не сработает ложно.
    message = {"message_id": echo.get("message_id") or -time.time_ns(), "date": int(time.time()),
               "chat": {"id": chat_id, "type": "private"}, "from": user, "text": text}
    log.info("Демо: шаг %s от %s", rest, user["id"])
    if text.startswith("/"):
        commands.handle(message)
    else:
        messages.handle(message)
