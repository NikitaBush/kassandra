"""Настройка секции: /setup, /kids, приглашения, сводка. Без Telegram — вызывается и из seed_demo.py.

Ошибки ввода — SetupError с текстом для человека; при ошибке в БД ничего не пишется.
"""
import logging
import re
import secrets

import config
import db
import fmt
import mcp_client

log = logging.getLogger(__name__)

MODES = {
    "per_session": "per_session", "занятие": "per_session", "за занятие": "per_session", "разово": "per_session",
    "monthly": "monthly", "абонемент": "monthly", "месяц": "monthly", "в месяц": "monthly",
}


class SetupError(Exception):
    pass


# ---------- чтение ----------

def by_chat(chat_id: int):
    return db.one("SELECT * FROM sections WHERE chat_id = ?", (chat_id,))


def schedule(section_id: int) -> dict[int, str]:
    rows = db.q("SELECT weekday, start_time FROM schedule WHERE section_id = ? ORDER BY weekday", (section_id,))
    return {r["weekday"]: r["start_time"] for r in rows}


def members(section_id: int):
    return db.q("SELECT * FROM members WHERE section_id = ? AND active = 1 ORDER BY id", (section_id,))


def member_days(member_id: int) -> list[int]:
    return [r["weekday"] for r in db.q(
        "SELECT weekday FROM member_days WHERE member_id = ? ORDER BY weekday", (member_id,))]


def migrate_chat(old_chat_id: int, new_chat_id: int) -> None:
    """Группа стала супергруппой → у неё новый chat_id. Секция переезжает за ней."""
    sec = by_chat(old_chat_id)
    if sec is None:
        return
    db.run("UPDATE sections SET chat_id = ? WHERE id = ?", (new_chat_id, sec["id"]))
    db.audit("chat_migrated", sec["id"], None, {"from": old_chat_id, "to": new_chat_id})


# ---------- /setup ----------

def parse_setup(args: str) -> dict:
    """'Футбол 2016; Пн Ср Пт 17:00; 500; per_session' → dict. Режим необязателен."""
    parts = [p.strip() for p in args.split(";")]
    if len(parts) < 3 or not parts[0]:
        raise SetupError(
            "Формат: /setup Название; дни и время; цена; режим\n"
            "Пример: /setup Футбол 2016; Пн Ср Пт 17:00; 500; per_session\n"
            "Режим: per_session (за занятие) или monthly (абонемент, цена за месяц).")
    title, sched_text, price_text = parts[0], parts[1], parts[2]
    mode_text = parts[3].lower() if len(parts) > 3 and parts[3] else "per_session"

    sched = parse_schedule(sched_text)
    price_kop = fmt.parse_rub(price_text)
    if price_kop is None or price_kop == 0:
        raise SetupError(f"Цена «{price_text}» — не число. Пример: 500")
    mode = MODES.get(mode_text)
    if mode is None:
        raise SetupError(f"Режим «{mode_text}» не понял. Варианты: per_session или monthly")
    return {"title": title[:100], "schedule": sched, "price_kop": price_kop, "billing_mode": mode}


def parse_schedule(text: str) -> dict[int, str]:
    """'Пн Ср Пт 17:00' или 'Пн 17:00 Ср 18:30' → {0: '17:00', 2: '18:30'}."""
    result, pending, last_time = {}, [], None
    for token in text.replace(",", " ").split():
        day = fmt.parse_weekday(token)
        if day is not None:
            pending.append(day)
            continue
        m = fmt.TIME_RE.match(token)
        if not m:
            raise SetupError(f"«{token}» — не день недели и не время. Пример: Пн Ср Пт 17:00")
        last_time = f"{int(m.group(1)):02d}:{m.group(2)}"
        if not pending:
            raise SetupError(f"Время {last_time} без дня недели. Пример: Пн Ср Пт 17:00")
        for d in pending:
            result[d] = last_time
        pending = []
    if pending:
        if last_time is None:
            raise SetupError("Не указано время занятий. Пример: Пн Ср Пт 17:00")
        for d in pending:
            result[d] = last_time
    if not result:
        raise SetupError("Не указаны дни занятий. Пример: Пн Ср Пт 17:00")
    return dict(sorted(result.items()))


def setup(chat_id: int, owner_tg_id: int, cfg: dict) -> tuple[int, bool]:
    """Создаёт или обновляет секцию чата. → (section_id, created). Проверку владельца делает вызывающий."""
    shop_id = config.env("YOOKASSA_SHOP_ID") or None
    with db.transaction():
        row = by_chat(chat_id)
        if row is None:
            section_id = db.run(
                "INSERT INTO sections (title, chat_id, owner_tg_id, billing_mode, price_kop, yk_shop_id) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (cfg["title"], chat_id, owner_tg_id, cfg["billing_mode"], cfg["price_kop"], shop_id))
            created = True
        else:
            section_id = row["id"]
            db.run("UPDATE sections SET title = ?, billing_mode = ?, price_kop = ?, "
                   "yk_shop_id = COALESCE(yk_shop_id, ?) WHERE id = ?",
                   (cfg["title"], cfg["billing_mode"], cfg["price_kop"], shop_id, section_id))
            created = False
        db.run("DELETE FROM schedule WHERE section_id = ?", (section_id,))
        for day, start in cfg["schedule"].items():
            db.run("INSERT INTO schedule (section_id, weekday, start_time) VALUES (?, ?, ?)",
                   (section_id, day, start))
        db.audit("section_created" if created else "section_updated", section_id, owner_tg_id, {
            "title": cfg["title"], "billing_mode": cfg["billing_mode"], "price_kop": cfg["price_kop"],
            "schedule": {fmt.WEEKDAYS[d]: t for d, t in cfg["schedule"].items()},
        })
    return section_id, created


# ---------- /shop ----------

SHOP_ID_RE = re.compile(r"^\d{3,12}$")
# Только имена вида *_MCP_TOKEN: токен уходит Bearer-заголовком на сервер MCP ЮKassa,
# и другие секреты бота (TG_TOKEN, ANTHROPIC_API_KEY) туда попасть не должны.
TOKEN_ENV_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,50}MCP_TOKEN$")


def looks_like_secret(value: str) -> bool:
    """Похоже, что прислали сам токен, а не имя переменной."""
    return len(value) >= 20 and not TOKEN_ENV_RE.match(value)


def bind_shop(sec, actor_tg_id: int, shop_id: str, token_env: str, probe) -> int:
    """/shop: магазин и имя переменной с MCP-токеном → sections. probe(token_env) → число инструментов MCP.
    → число инструментов. Ошибка — SetupError с понятным текстом (значение токена в нём не бывает)."""
    if not SHOP_ID_RE.match(shop_id):
        raise SetupError("ShopID — это число из личного кабинета ЮKassa, например 1234567.")
    if not TOKEN_ENV_RE.match(token_env):
        raise SetupError("Второе — имя переменной из .env, заглавными и с окончанием _MCP_TOKEN, "
                         "например CLIENT2_MCP_TOKEN. Сам токен в чат не пишите.")
    if not config.env(token_env):
        raise SetupError(f"Переменной {token_env} нет в окружении бота. Добавьте её в .env на сервере "
                         f"и перезапустите бота, потом повторите /shop.")
    if token_env != "YOOKASSA_MCP_TOKEN":
        other = db.one("SELECT id FROM sections WHERE mcp_token_env = ? AND owner_tg_id <> ?",
                       (token_env, sec["owner_tg_id"]))
        if other is not None:
            raise SetupError(f"Переменная {token_env} уже привязана к секции другого тренера.")
    try:
        n_tools = probe(token_env)
    except Exception as e:
        token = config.env(token_env)
        log.warning("/shop %s: %s", token_env, str(e).replace(token, "<TOKEN>") if token else e)
        text = str(e).replace(token, "<TOKEN>") if token else str(e)
        raise SetupError(f"MCP ЮKassa с токеном из {token_env} не ответил: {mcp_client.short_error(text)}") from None
    db.run("UPDATE sections SET yk_shop_id = ?, mcp_token_env = ? WHERE id = ?", (shop_id, token_env, sec["id"]))
    db.audit("shop_bound", sec["id"], actor_tg_id, {"shop_id": shop_id, "token_env": token_env,
                                                    "previous_shop_id": sec["yk_shop_id"],
                                                    "previous_token_env": sec["mcp_token_env"],
                                                    "mcp_tools": n_tools})
    return n_tools


def kids_outside_schedule(section_id: int) -> list[str]:
    """Дети, у которых есть дни вне текущего расписания (после смены /setup)."""
    sched = schedule(section_id)
    out = []
    for m in members(section_id):
        extra = [d for d in member_days(m["id"]) if d not in sched]
        if extra:
            out.append(f"{m['name']} ({fmt.days_str(extra)})")
    return out


# ---------- /kids ----------

def parse_kids(args: str, sched: dict[int, str]) -> list[tuple[str, list[int]]]:
    """'Лёша:Пн,Ср; Маша; Петя' → [('Лёша', [0, 2]), ('Маша', [все дни секции]), ...]."""
    if not args.strip():
        raise SetupError("Формат: /kids Лёша:Пн,Ср; Маша; Петя; Ваня\nБез дней — ребёнок ходит во все дни секции.")
    kids, errors, seen = [], [], set()
    for chunk in args.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        name, _, days_text = chunk.partition(":")
        name = " ".join(name.split())[:50]
        if not name:
            errors.append(f"«{chunk}»: нет имени")
            continue
        if name.lower() in seen:
            errors.append(f"{name}: указан дважды")
            continue
        seen.add(name.lower())
        if not days_text.strip():
            kids.append((name, sorted(sched)))
            continue
        days, bad = set(), []
        for token in days_text.replace(",", " ").split():
            day = fmt.parse_weekday(token)
            if day is None:
                bad.append(f"«{token}» — не день недели")
            elif day not in sched:
                bad.append(f"в {fmt.WEEKDAYS[day]} занятий нет (расписание: {fmt.days_str(sched)})")
            else:
                days.add(day)
        if bad:
            errors.append(f"{name}: " + "; ".join(bad))
        elif not days:
            errors.append(f"{name}: не указаны дни")
        else:
            kids.append((name, sorted(days)))
    if errors:
        raise SetupError("Ничего не сохранил, поправьте:\n• " + "\n• ".join(errors))
    if not kids:
        raise SetupError("Не нашёл ни одного имени. Формат: /kids Лёша:Пн,Ср; Маша")
    return kids


def set_kids(section_id: int, actor_tg_id: int, kids: list[tuple[str, list[int]]]) -> tuple[list[str], list[str]]:
    """Добавляет детей или обновляет дни у существующих (по имени). → (добавлены, обновлены)."""
    added, updated = [], []
    with db.transaction():
        for name, days in kids:
            row = db.one("SELECT id FROM members WHERE section_id = ? AND lower(name) = lower(?) AND active = 1",
                         (section_id, name))
            if row is None:
                member_id = db.run("INSERT INTO members (section_id, name) VALUES (?, ?)", (section_id, name))
                added.append(name)
            else:
                member_id = row["id"]
                db.run("DELETE FROM member_days WHERE member_id = ?", (member_id,))
                updated.append(name)
            for d in days:
                db.run("INSERT INTO member_days (member_id, weekday) VALUES (?, ?)", (member_id, d))
        db.audit("kids_set", section_id, actor_tg_id,
                 {"kids": {n: [fmt.WEEKDAYS[d] for d in ds] for n, ds in kids}, "added": added, "updated": updated})
    return added, updated


# ---------- приглашения ----------

def invite_codes(section_id: int, actor_tg_id: int) -> list[tuple[str, str]]:
    """Код приглашения на каждого ребёнка (существующий переиспользуется). → [(имя, код)]."""
    result, created = [], []
    with db.transaction():
        for m in members(section_id):
            row = db.one("SELECT code FROM invites WHERE member_id = ? ORDER BY created_at LIMIT 1", (m["id"],))
            if row:
                code = row["code"]
            else:
                code = secrets.token_urlsafe(6)  # 8 символов [A-Za-z0-9_-]
                db.run("INSERT INTO invites (code, member_id) VALUES (?, ?)", (code, m["id"]))
                created.append(m["name"])
            result.append((m["name"], code))
        if created:
            db.audit("invites_created", section_id, actor_tg_id, {"kids": created})
    return result


def invite_link(bot_username: str, code: str) -> str:
    return f"https://t.me/{bot_username}?start=i{code}"


# ---------- сводка ----------

def summary(section_id: int) -> str:
    s = db.one("SELECT * FROM sections WHERE id = ?", (section_id,))
    sched = schedule(section_id)
    by_time: dict[str, list[int]] = {}
    for d, t in sched.items():
        by_time.setdefault(t, []).append(d)
    sched_text = "; ".join(f"{fmt.days_str(ds)} {t}" for t, ds in by_time.items()) or "не задано"
    price_text = (f"{fmt.rub(s['price_kop'])} за занятие" if s["billing_mode"] == "per_session"
                  else f"абонемент {fmt.rub(s['price_kop'])} в месяц")
    lines = [
        f"«{s['title']}»",
        f"Расписание: {sched_text}",
        f"Оплата: {price_text}",
    ]
    if s["billing_mode"] == "per_session":
        lines.append("Пропуск с предупреждением: " + ("вычитается" if s["skip_warned"] else "не вычитается")
                     + "; без предупреждения: " + ("вычитается" if s["skip_unwarned"] else "решает тренер"))
    lines.append(f"Магазин ЮKassa: {s['yk_shop_id'] or 'не указан'} · токен MCP — переменная {s['mcp_token_env']}")
    kids = members(section_id)
    lines.append(f"\nДети ({len(kids)}):" if kids else "\nДетей пока нет — добавьте: /kids Лёша:Пн,Ср; Маша")
    for m in kids:
        days = member_days(m["id"])
        days_text = "все дни" if set(days) == set(sched) else fmt.days_str(days)
        price = f" · {fmt.rub(m['price_kop'])}" if m["price_kop"] is not None else ""
        parents = db.q("SELECT name, phone FROM guardians WHERE member_id = ? ORDER BY linked_at", (m["id"],))
        if parents:
            p_text = ", ".join(f"{p['name'] or 'родитель'}{' 📱' if p['phone'] else ' (нет телефона)'}"
                               for p in parents)
        else:
            p_text = "родитель не привязан"
        lines.append(f"• {m['name']} — {days_text}{price} · {p_text}")
    return "\n".join(lines)
