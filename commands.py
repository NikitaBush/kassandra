"""Команды бота. Здесь только разбор, проверка прав и ответ; логика — в section.py / onboarding.py."""
import logging
import re

import billing
import bills_ui
import db
import onboarding
import section
import tg

log = logging.getLogger(__name__)

_COMMANDS = {}
BOT_USERNAME = ""  # заполняет main.py после getMe

_CMD_RE = re.compile(r"^/([A-Za-z0-9_]+)(?:@([A-Za-z0-9_]+))?(?:\s+(.*))?$", re.S)


def command(name: str):
    def deco(fn):
        _COMMANDS[name] = fn
        return fn
    return deco


def parse(text: str) -> tuple[str, str] | None:
    """'/ping@KassandraBot arg' → ('ping', 'arg'). Команда другому боту → None."""
    m = _CMD_RE.match(text.strip())
    if not m:
        return None
    name, target, args = m.group(1).lower(), m.group(2), (m.group(3) or "").strip()
    if target and BOT_USERNAME and target.lower() != BOT_USERNAME.lower():
        return None
    return name, args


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


# ---------- помощники ----------

def _reply(message: dict, text: str, **kw) -> None:
    tg.send(message["chat"]["id"], text, reply_to=message.get("message_id"), **kw)


def _is_group(message: dict) -> bool:
    return message["chat"].get("type") in ("group", "supergroup")


def _owner_section(message: dict):
    """Секция этого чата, если вызвал владелец. Иначе отвечает сам и возвращает None."""
    if not _is_group(message):
        _reply(message, "Эта команда работает в группе секции.")
        return None
    sec = section.by_chat(message["chat"]["id"])
    if sec is None:
        _reply(message, "Секция ещё не настроена. Начните с /setup Футбол 2016; Пн Ср Пт 17:00; 500; per_session")
        return None
    if sec["owner_tg_id"] != message["from"]["id"]:
        _reply(message, "Эту команду может вызвать только тренер секции.")
        return None
    return sec


# ---------- команды ----------

@command("ping")
def ping(message: dict, args: str) -> None:
    _reply(message, "Кассандра на связи")


@command("setup")
def setup(message: dict, args: str) -> None:
    if not _is_group(message):
        _reply(message, "Вызовите /setup в группе секции.")
        return
    chat_id, user_id = message["chat"]["id"], message["from"]["id"]
    sec = section.by_chat(chat_id)
    if sec is not None and sec["owner_tg_id"] != user_id:
        _reply(message, "Секцию в этом чате уже настроил тренер — менять её может только он.")
        return
    try:
        cfg = section.parse_setup(args)
    except section.SetupError as e:
        _reply(message, str(e))
        return
    section_id, created = section.setup(chat_id, user_id, cfg)
    head = "Секция создана. Вы — тренер (владелец)." if created else "Настройки обновлены."
    text = f"{head}\n\n{section.summary(section_id)}"
    outside = section.kids_outside_schedule(section_id)
    if outside:
        text += "\n\n⚠️ У детей есть дни вне нового расписания: " + ", ".join(outside) + ". Поправьте через /kids."
    elif created:
        text += "\n\nДальше: /kids Лёша:Пн,Ср; Маша; Петя; Ваня"
    _reply(message, text)


@command("kids")
def kids(message: dict, args: str) -> None:
    sec = _owner_section(message)
    if sec is None:
        return
    try:
        parsed = section.parse_kids(args, section.schedule(sec["id"]))
    except section.SetupError as e:
        _reply(message, str(e))
        return
    added, updated = section.set_kids(sec["id"], message["from"]["id"], parsed)
    parts = []
    if added:
        parts.append("Добавил: " + ", ".join(added))
    if updated:
        parts.append("Обновил дни: " + ", ".join(updated))
    _reply(message, "\n".join(parts) + "\n\nДальше: /invite — пришлю в личку ссылки для родителей.")


@command("invite")
def invite(message: dict, args: str) -> None:
    sec = _owner_section(message)
    if sec is None:
        return
    codes = section.invite_codes(sec["id"], message["from"]["id"])
    if not codes:
        _reply(message, "Детей пока нет — добавьте: /kids Лёша:Пн,Ср; Маша")
        return
    lines = [f"Ссылки-приглашения для родителей, секция «{sec['title']}».",
             "Отправьте каждому родителю ссылку его ребёнка:", ""]
    lines += [f"{name}: {section.invite_link(BOT_USERNAME, code)}" for name, code in codes]
    try:
        tg.send(message["from"]["id"], "\n".join(lines))
    except tg.TelegramError as e:
        log.info("Личка владельцу недоступна: %s", e)
        _reply(message, f"Не могу написать вам в личку. Откройте https://t.me/{BOT_USERNAME}, "
                        f"нажмите «Старт» и повторите /invite.")
        return
    _reply(message, f"Отправил ссылки-приглашения в личку (детей: {len(codes)}).")


@command("section")
def show_section(message: dict, args: str) -> None:
    sec = _owner_section(message)
    if sec is None:
        return
    _reply(message, section.summary(sec["id"]))


@command("bill")
def bill(message: dict, args: str) -> None:
    """/bill [ГГГГ-ММ] — в группе секции или в личке тренера."""
    user_id = message["from"]["id"]
    if _is_group(message):
        sec = _owner_section(message)
        if sec is None:
            return
    else:
        own = db.q("SELECT * FROM sections WHERE owner_tg_id = ? ORDER BY id", (user_id,))
        if not own:
            _reply(message, "Счёт может запросить только тренер секции.")
            return
        if len(own) > 1:
            _reply(message, "У вас несколько секций — вызовите /bill в группе нужной.")
            return
        sec = own[0]
    try:
        answer = bills_ui.send_bill(sec, args.split()[0] if args else None, user_id)
    except billing.BillError as e:
        _reply(message, str(e))
        return
    except tg.TelegramError as e:
        log.info("Личка тренеру недоступна: %s", e)
        _reply(message, f"Не могу написать вам в личку. Откройте https://t.me/{BOT_USERNAME}, "
                        f"нажмите «Старт» и повторите /bill.")
        return
    if _is_group(message):
        _reply(message, answer)


@command("start")
def start(message: dict, args: str) -> None:
    if message["chat"].get("type") != "private":
        return
    if args.startswith("i") and len(args) > 1:
        onboarding.start_invite(message, args[1:])
        return
    _reply(message, "Здравствуйте! Я Кассандра — помощник детской секции: пропуски, счета и оплата.\n"
                    "Родителям: откройте ссылку-приглашение от тренера.\n"
                    "Тренерам: добавьте меня в группу секции и вызовите там /setup.")
