"""Нажатия inline-кнопок. callback_data короткая: '<префикс>:<id>:<действие>'.

Обработчики регистрируются по префиксу декоратором @on('a') и т.п. (появятся в следующих шагах).
"""
import logging

import tg

log = logging.getLogger(__name__)

_HANDLERS = {}


def on(prefix: str):
    def deco(fn):
        _HANDLERS[prefix] = fn
        return fn
    return deco


def handle(cq: dict) -> None:
    data = cq.get("data") or ""
    prefix, _, rest = data.partition(":")
    fn = _HANDLERS.get(prefix)
    if fn is None:
        log.warning("Неизвестная кнопка: %r", data)
        tg.answer_callback(cq["id"], "Кнопка устарела")
        return
    fn(cq, rest)
