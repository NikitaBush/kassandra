"""Команды бота. Здесь только разбор, проверка прав и ответ; логика — в section.py / onboarding.py."""
import logging
import re
import threading
from datetime import date

import agent_ui
import ask
import billing
import bills_ui
import db
import demo
import mcp_client
import onboarding
import payments
import ratelimit
import report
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


def _coach_section(message: dict, cmd: str, not_coach: str):
    """Секция тренера: в группе — её секция (если вызвал владелец); в личке — демо-секция этой лички,
    иначе единственная его секция."""
    if _is_group(message):
        return _owner_section(message)
    here = section.by_chat(message["chat"]["id"])
    if here is not None and here["owner_tg_id"] == message["from"]["id"]:
        return here
    own = db.q("SELECT * FROM sections WHERE owner_tg_id = ? ORDER BY id", (message["from"]["id"],))
    if not own:
        _reply(message, not_coach)
        return None
    if len(own) > 1:
        _reply(message, f"У вас несколько секций — вызовите /{cmd} в группе нужной.")
        return None
    return own[0]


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


@command("shop")
def shop(message: dict, args: str) -> None:
    """/shop <ShopID> <ИМЯ_ПЕРЕМЕННОЙ> — свой магазин ЮKassa. Токен — в .env на сервере, в чат только имя."""
    parts = (args or "").split()
    if len(parts) > 1 and section.looks_like_secret(parts[1]):
        # Похоже, прислали сам токен: убираем сообщение из чата (нужны права админа) и не повторяем его в ответе.
        try:
            tg.call("deleteMessage", {"chat_id": message["chat"]["id"], "message_id": message["message_id"]})
            removed = "Сообщение удалил."
        except tg.TelegramError:
            removed = "Удалите это сообщение сами."
        _reply(message, f"Похоже, это сам токен — в чат его писать нельзя. {removed} "
                        f"Перевыпустите токен в ЮKassa, положите его в .env на сервере под именем вроде "
                        f"CLIENT2_MCP_TOKEN и пришлите /shop <ShopID> CLIENT2_MCP_TOKEN.")
        return
    sec = _owner_section(message)
    if sec is None:
        return
    if len(parts) != 2:
        _reply(message, "Формат: /shop <ShopID> <имя переменной из .env>\n"
                        "Пример: /shop 1234567 CLIENT2_MCP_TOKEN\n"
                        "Сам токен кладётся в .env на сервере, в чат пишется только имя переменной.")
        return
    try:
        n = section.bind_shop(sec, message["from"]["id"], parts[0], parts[1], mcp_client.probe)
    except section.SetupError as e:
        _reply(message, str(e))
        return
    _reply(message, f"Магазин {parts[0]} подключён, инструментов MCP: {n}")


@command("ask")
def ask_cmd(message: dict, args: str) -> None:
    """/ask <вопрос> — агент смотрит платежи, возвраты и чеки в ЮKassa (только чтение), ответ тренеру в личку."""
    sec = _coach_section(message, "ask", "Это команда тренера секции.")
    if sec is None:
        return
    question = (args or "").strip()
    if not question:
        _reply(message, "Например: /ask кто не оплатил декабрь и были ли возвраты?")
        return
    coach, user_id = sec["owner_tg_id"], message["from"]["id"]
    # 1 вопрос одновременно на человека и 2 процесса claude на весь бот — без очереди.
    if not ratelimit.ASK_SLOTS.acquire(user_id):
        _reply(message, "Я ещё думаю над прошлым вопросом, подождите")
        return
    if not ratelimit.ASK_HOURLY.hit(user_id):
        ratelimit.ASK_SLOTS.release(user_id)
        minutes = -(-ratelimit.ASK_HOURLY.retry_in(user_id) // 60)
        _reply(message, f"Не больше {ratelimit.ASK_HOURLY.limit} вопросов в час — следующий можно через {minutes} мин.")
        return
    try:
        tg.send(coach, "Смотрю в ЮKassa…")
    except tg.TelegramError:
        ratelimit.ASK_SLOTS.release(user_id)
        _reply(message, f"Не могу написать вам в личку. Откройте https://t.me/{BOT_USERNAME}, "
                        f"нажмите «Старт» и повторите /ask.")
        return
    if _is_group(message):
        _reply(message, "Отвечу в личку.")

    def work():
        try:
            answer = ask.ask(sec, question, user_id)
        except Exception:
            log.exception("/ask")
            answer = "Не получилось ответить — посмотрите лог бота."
        finally:
            ratelimit.ASK_SLOTS.release(user_id)
        try:
            tg.send(coach, answer)
        except tg.TelegramError as e:
            log.warning("/ask: личка: %s", e)

    try:
        threading.Thread(target=work, daemon=True, name="ask").start()
    except Exception:
        ratelimit.ASK_SLOTS.release(user_id)
        raise


@command("bill")
def bill(message: dict, args: str) -> None:
    """/bill [ГГГГ-ММ] — в группе секции или в личке тренера."""
    user_id = message["from"]["id"]
    sec = _coach_section(message, "bill", "Счёт может запросить только тренер секции.")
    if sec is None:
        return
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


@command("report")
def report_cmd(message: dict, args: str) -> None:
    """/report [ГГГГ-ММ] — итоги месяца тренеру в личку. Только чтение из БД."""
    sec = _coach_section(message, "report", "Итоги месяца может запросить только тренер секции.")
    if sec is None:
        return
    month = args.split()[0] if args.strip() else date.today().strftime("%Y-%m")
    if not billing.MONTH_RE.match(month):
        _reply(message, "Месяц — в формате ГГГГ-ММ, например /report 2026-12")
        return
    try:
        tg.send(sec["owner_tg_id"], report.month_text(sec["id"], month))
    except tg.TelegramError as e:
        log.info("Личка тренеру недоступна: %s", e)
        _reply(message, f"Не могу написать вам в личку. Откройте https://t.me/{BOT_USERNAME}, "
                        f"нажмите «Старт» и повторите /report.")
        return
    if _is_group(message):
        _reply(message, "Итоги — у вас в личке.")


@command("agent")
def agent_cmd(message: dict, args: str) -> None:
    """/agent — тренеру в личку: нерешённые предложения агента (возвраты, напоминания, автоплатёж)."""
    sec = _coach_section(message, "agent", "Это команда тренера секции.")
    if sec is None:
        return
    try:
        n = agent_ui.agent_command(sec)
    except tg.TelegramError as e:
        log.info("Личка тренеру недоступна: %s", e)
        _reply(message, f"Не могу написать вам в личку. Откройте https://t.me/{BOT_USERNAME}, "
                        f"нажмите «Старт» и повторите /agent.")
        return
    if _is_group(message):
        _reply(message, f"Предложений: {n} — у вас в личке." if n else "Предложений нет.")


@command("demo")
def demo_cmd(message: dict, args: str) -> None:
    """/demo в личке — своя демо-секция (тренер + родитель всех детей). Повторно — сброс."""
    if _is_group(message):
        _reply(message, f"Демо запускается в личке: откройте https://t.me/{BOT_USERNAME} и напишите /demo")
        return
    if not ratelimit.DEMO_RESET.hit(message["from"]["id"]):
        _reply(message, f"Демо только что сброшено — повторить можно через "
                        f"{ratelimit.DEMO_RESET.retry_in(message['from']['id'])} с.")
        return
    sid, created, need_phone = demo.start(message["from"])
    _reply(message, demo.scenario(sid, created), markup=demo.steps_markup())
    if not need_phone:          # телефон есть — сразу клавиатура сценария внизу экрана
        tg.send(message["chat"]["id"], demo.KEYBOARD_TEXT, markup=demo.keyboard())
    if need_phone:
        tg.send(message["chat"]["id"], "Для чеков об оплате нужен ваш телефон (так требует ЮKassa). "
                + onboarding.PHONE_TEXT, markup=onboarding.PHONE_KEYBOARD)


@command("autopay")
def autopay(message: dict, args: str) -> None:
    """/autopay off|on — родитель в личке отключает/включает списание с сохранённой карты."""
    if _is_group(message):
        _reply(message, "Автоплатёж настраивается в личке со мной: /autopay off")
        return
    user_id = message["from"]["id"]
    arg = (args or "").strip().lower()
    cards = db.q("SELECT s.enabled, s.title, m.name FROM saved_methods s JOIN members m ON m.id = s.member_id "
                 "WHERE s.payer_tg_id = ? ORDER BY m.name", (user_id,))
    if not cards:
        _reply(message, "Сохранённых карт нет — автоплатёж не подключён. Каждый месяц пришлю ссылку на оплату.")
        return
    if arg in ("off", "on"):
        payments.set_autopay(user_id, arg == "on")
        _reply(message, "Автоплатёж отключён — дальше буду присылать ссылки на оплату." if arg == "off" else
                        "Автоплатёж включён: списание только после подтверждения тренера. Отключить: /autopay off")
        return
    state = "\n".join(f"{c['name']}: {'включён' if c['enabled'] else 'отключён'}"
                      f"{' (карта ' + c['title'] + ')' if c['title'] else ''}" for c in cards)
    _reply(message, f"Автоплатёж:\n{state}\n\n/autopay off — отключить, /autopay on — включить.")


HELP = """Кассандра — пропуски, счета и оплата детской секции.
Тренеру (в группе секции):
/setup — настроить секцию: название; дни и время; цена
/kids — дети и их дни · /invite — ссылки для родителей
/bill — счёт за месяц · /report — итоги месяца
/agent — предложения агента · /ask — вопрос про платежи
/shop — подключить свой магазин ЮKassa

Родителю: просто пишите в чат «Маши не будет», «Сколько за декабрь?»
Отключить списание с сохранённой карты: /autopay off

Попробовать: /demo в личке со мной"""

MENU_PRIVATE = [
    ("demo", "Попробовать бота (демо-секция)"), ("bill", "Счёт за месяц"), ("agent", "Предложения агента"),
    ("ask", "Спросить про платежи"), ("report", "Итоги месяца"), ("autopay", "Автоплатёж вкл/выкл"),
    ("help", "Что умеет бот"),
]
MENU_GROUP = [
    ("setup", "Настроить секцию"), ("kids", "Дети и их дни"), ("invite", "Ссылки для родителей"),
    ("bill", "Счёт за месяц"), ("report", "Итоги месяца"), ("agent", "Предложения агента"),
    ("ask", "Спросить про платежи"), ("section", "Настройки секции"), ("shop", "Свой магазин ЮKassa"),
    ("help", "Что умеет бот"),
]


def setup_menu() -> None:
    """Меню команд при старте: отдельно для лички и для групп. Сбой — только warning, бот работает дальше."""
    for scope, items in (("all_private_chats", MENU_PRIVATE), ("all_group_chats", MENU_GROUP)):
        try:
            tg.set_my_commands([{"command": c, "description": d} for c, d in items], scope)
        except tg.TelegramError as e:
            log.warning("Меню команд (%s): %s", scope, e)


@command("help")
def help_cmd(message: dict, args: str) -> None:
    _reply(message, HELP)


@command("start")
def start(message: dict, args: str) -> None:
    if message["chat"].get("type") != "private":
        return
    if args.startswith("i") and len(args) > 1:
        onboarding.start_invite(message, args[1:])
        return
    if args == "demo":                       # t.me/<бот>?start=demo — сразу в демо (лимит DEMO_RESET тот же)
        demo_cmd(message, "")
        return
    _reply(message, "Попробовать за 2 минуты: /demo — личная демо-секция, ничего настраивать не надо.\n"
                    "Здравствуйте! Я Кассандра — помощник детской секции: пропуски, счета и оплата.\n"
                    "Родителям: откройте ссылку-приглашение от тренера.\n"
                    "Тренерам: добавьте меня в группу секции и вызовите там /setup.")
