"""Тонкая обёртка над Telegram Bot API (requests). Токен в логи не попадает."""
import logging
import time

import requests

import config

log = logging.getLogger(__name__)

API = "https://api.telegram.org/bot{token}/{method}"
ALLOWED_UPDATES = ["message", "callback_query"]

_session = requests.Session()
RETRY_DELAY = 2                     # сетевой сбой → один повтор через 2 с (кроме getUpdates)
_sleep = time.sleep


class TelegramError(Exception):
    pass


def _redact(text: str) -> str:
    return text.replace(config.TG_TOKEN, "<TOKEN>") if config.TG_TOKEN else text


def call(method: str, params: dict | None = None, http_timeout: float = 15):
    """Вызов метода API. Возвращает result или бросает TelegramError (без токена в тексте)."""
    url = API.format(token=config.TG_TOKEN, method=method)
    attempts = 1 if method == "getUpdates" else 2      # getUpdates и так повторяет цикл опроса
    for attempt in range(1, attempts + 1):
        try:
            resp = _session.post(url, json=params or {}, timeout=http_timeout)
            data = resp.json()
            break
        except (requests.ConnectionError, requests.Timeout) as e:
            if attempt == attempts:
                raise TelegramError(f"{method}: {_redact(str(e))}") from None
            log.warning("Telegram %s: сеть (%s) — повтор через %d с", method, type(e).__name__, RETRY_DELAY)
            _sleep(RETRY_DELAY)
        except (requests.RequestException, ValueError) as e:
            raise TelegramError(f"{method}: {_redact(str(e))}") from None
    if not data.get("ok"):
        raise TelegramError(f"{method}: {data.get('error_code')} {data.get('description')}")
    return data["result"]


def get_updates(offset: int | None, poll_seconds: int = 30) -> list[dict]:
    params = {"timeout": poll_seconds, "allowed_updates": ALLOWED_UPDATES}
    if offset is not None:
        params["offset"] = offset
    return call("getUpdates", params, http_timeout=poll_seconds + 10)


def get_me() -> dict:
    return call("getMe")


def send(chat_id: int, text: str, reply_to: int | None = None, markup: dict | None = None,
         html: bool = False) -> dict:
    params = {"chat_id": chat_id, "text": text}
    if reply_to:
        params["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
    if markup:
        params["reply_markup"] = markup
    if html:
        params["parse_mode"] = "HTML"
    return call("sendMessage", params)


def set_my_commands(commands: list[dict], scope_type: str) -> None:
    """Меню команд для типа чатов: scope_type — all_private_chats | all_group_chats."""
    call("setMyCommands", {"commands": commands, "scope": {"type": scope_type}})


def typing(chat_id: int) -> None:
    call("sendChatAction", {"chat_id": chat_id, "action": "typing"})


def edit(chat_id: int, message_id: int, text: str, markup: dict | None = None, html: bool = False) -> dict:
    params = {"chat_id": chat_id, "message_id": message_id, "text": text}
    if markup:
        params["reply_markup"] = markup
    if html:
        params["parse_mode"] = "HTML"
    return call("editMessageText", params)


def answer_callback(callback_id: str, text: str | None = None, alert: bool = False) -> None:
    params = {"callback_query_id": callback_id}
    if text:
        params["text"] = text
        params["show_alert"] = alert
    call("answerCallbackQuery", params)
