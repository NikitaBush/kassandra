"""Команды бота (/ping и далее /setup, /kids, /bill ...). Регистрация — декоратором @command."""
import logging

import tg

log = logging.getLogger(__name__)

_COMMANDS = {}
BOT_USERNAME = ""  # заполняет main.py после getMe


def command(name: str):
    def deco(fn):
        _COMMANDS[name] = fn
        return fn
    return deco


def parse(text: str) -> tuple[str, str] | None:
    """'/ping@KassandraBot arg' → ('ping', 'arg'). Команда другому боту → None."""
    if not text.startswith("/"):
        return None
    head, _, args = text.partition(" ")
    name, _, target = head[1:].partition("@")
    if target and BOT_USERNAME and target.lower() != BOT_USERNAME.lower():
        return None
    return name.lower(), args.strip()


def handle(message: dict) -> bool:
    """Выполняет команду, если она наша. True — команда обработана."""
    parsed = parse(message.get("text", ""))
    if not parsed:
        return False
    name, args = parsed
    fn = _COMMANDS.get(name)
    if fn is None:
        return False
    fn(message, args)
    return True


@command("ping")
def ping(message: dict, args: str) -> None:
    tg.send(message["chat"]["id"], "Кассандра на связи", reply_to=message.get("message_id"))
