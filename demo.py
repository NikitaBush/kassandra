"""/demo — личная демо-секция для жюри: попробовать бота без нашей группы.

Секция живёт в личке пользователя (chat_id = его tg_id). Он — тренер и родитель всех четырёх детей:
сообщения в личке разбираются как в группе, предложения тренеру приходят туда же.
Повторный /demo сбрасывает её (seed_demo.reset): пропуски, отмены, счета, платежи, карты, предложения.
"""
from datetime import date, timedelta

import billing
import db
import fmt
import seed_demo
import section

SETUP = "Демо · Футбол; Пн Ср Пт 17:00; 500; per_session"
KIDS = seed_demo.DEMO_KIDS          # Лёша:Пн,Ср; Маша; Петя; Ваня
TEST_CARD = "5555 5555 5555 4444"


def is_demo(sec) -> bool:
    """Демо-секция — та, чей чат совпадает с личкой владельца."""
    return sec is not None and sec["chat_id"] == sec["owner_tg_id"]


def _known_phone(tg_id: int) -> str | None:
    row = db.one("SELECT phone FROM guardians WHERE tg_id = ? AND phone IS NOT NULL ORDER BY linked_at DESC LIMIT 1",
                 (tg_id,))
    return row["phone"] if row else None


def lesha_skip_day(today: date) -> date:
    """Один пропуск Лёши (Пн/Ср) — первое его занятие в текущем месяце."""
    d = today.replace(day=1)
    while d.weekday() not in (0, 2):
        d += timedelta(days=1)
    return d


def start(user: dict, today: date | None = None) -> tuple[int, bool, bool]:
    """Создать или сбросить демо-секцию. → (section_id, создана_впервые, нужен_телефон)."""
    today = today or date.today()
    uid = user["id"]
    existing = section.by_chat(uid)
    if existing is not None:
        seed_demo.reset(uid, uid, SETUP, KIDS)
    else:
        seed_demo.seed(uid, uid, SETUP, KIDS)
    sid = section.by_chat(uid)["id"]
    phone = _known_phone(uid)
    name = user.get("first_name") or "Тренер"
    with db.transaction():
        for m in section.members(sid):
            db.run("INSERT OR IGNORE INTO guardians (member_id, tg_id, name, phone) VALUES (?, ?, ?, ?)",
                   (m["id"], uid, name, phone))
        if phone:
            db.run("UPDATE guardians SET phone = ? WHERE tg_id = ? AND phone IS NULL", (phone, uid))
        lesha = next(m for m in section.members(sid) if m["name"] == "Лёша")
        db.run("INSERT OR IGNORE INTO absences (member_id, day, warned, source, created_by) VALUES (?, ?, 1, 'coach', ?)",
               (lesha["id"], lesha_skip_day(today).isoformat(), uid))
        db.audit("demo_started" if existing is None else "demo_restarted", sid, uid, {"phone_known": bool(phone)})
    return sid, existing is None, phone is None


def _next_monday(today: date) -> date:
    """Ближайший понедельник после сегодняшнего дня — его и «отменяем» в сценарии."""
    d = today + timedelta(days=1)
    while d.weekday() != 0:
        d += timedelta(days=1)
    return d


def steps(today: date | None = None) -> list[tuple[str, str]]:
    """Шаги для кнопок под сценарием: (подпись кнопки, текст, который бот «напишет» за пользователя).
    Даты — те же, что в тексте сценария."""
    today = today or date.today()
    nxt = (today.replace(day=28) + timedelta(days=4)).strftime("%Y-%m")
    mon = _next_monday(today)
    return [
        ("▶️ 1. Маши в среду не будет", "Маши в среду не будет"),
        ("▶️ 2. Счёт /bill", "/bill"),
        ("▶️ 3. Отменить понедельник", f"В понедельник {mon.day}-го тренировки не будет"),
        (f"▶️ 4. Январь /bill {nxt}" if nxt.endswith("-01") else f"▶️ 4. {fmt.MONTHS[int(nxt[5:]) - 1].capitalize()} /bill {nxt}",
         f"/bill {nxt}"),
        ("▶️ 5. Чеки /ask пришли чеки по Маше", "/ask пришли чеки по Маше"),
        ("▶️ 6. Итоги /report", "/report"),
    ]


def steps_markup(today: date | None = None) -> dict:
    """Кнопки под сценарием, по одной в ряд. callback_data 'd:<шаг>' (обработка — demo_ui.py)."""
    return {"inline_keyboard": [[{"text": label, "callback_data": f"d:{i}"}]
                                for i, (label, _) in enumerate(steps(today), start=1)]}


def scenario(sid: int, created: bool, today: date | None = None) -> str:
    today = today or date.today()
    month = today.strftime("%Y-%m")
    nxt = (today.replace(day=28) + timedelta(days=4)).strftime("%Y-%m")
    mon = _next_monday(today)
    lines, _ = billing.calc_month(sid, month)
    lesha = next((ln for ln in lines if ln["name"] == "Лёша"), None)
    head = "Демо-секция готова." if created else "Демо-секция сброшена — всё с чистого листа."
    return "\n".join([
        f"{head} «Демо · Футбол»: Пн Ср Пт 17:00, 500 ₽ за занятие, дети Лёша (Пн, Ср), Маша, Петя, Ваня.",
        "Вы здесь и тренер, и родитель всех четверых. Пишите прямо сюда — как в чат секции; "
        "мои вопросы тренеру тоже придут сюда.",
        f"У Лёши уже есть пропуск {fmt.day_short(lesha_skip_day(today))}"
        + (f" — за {fmt.month_title(month, today.year)} у него {fmt.rub(lesha['amount_kop'])}." if lesha else "."),
        "",
        "Сценарий:",
        "1. Напишите «Маши в среду не будет» → подтвердите ✅, если спрошу.",
        f"2. /bill → ✅. Оплатите по кнопке «Оплатить: Маша» тестовой картой {TEST_CARD} "
        "(срок — любой будущий, CVC — любой).",
        f"3. «В понедельник {mon.day}-го тренировки не будет» → ✅ → агент предложит вернуть деньги за занятие.",
        f"4. /bill {nxt} → ✅ → агент предложит списать автоплатежом с сохранённой карты.",
        "5. /ask пришли чеки по Маше — агент сам достанет чеки из ЮKassa",
        "6. /report — итоги месяца",
        "Ещё: /agent — все предложения агента, которые ждут решения",
        "",
        "Можно кнопками ниже ▾ — бот сам напишет шаг за вас (оплата — вручную, по кнопке в счёте).",
        "Начать заново — снова /demo.",
    ])
