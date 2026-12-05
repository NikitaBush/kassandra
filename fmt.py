"""Общие форматы: дни недели (0 = Пн), рубли ↔ копейки для людей."""
import re
from decimal import Decimal, InvalidOperation

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_ACC = ["понедельника", "вторника", "среды", "четверга", "пятницы", "субботы", "воскресенья"]

_DAY_ALIASES = {
    "пн": 0, "пон": 0, "понедельник": 0,
    "вт": 1, "вто": 1, "вторник": 1,
    "ср": 2, "сре": 2, "среда": 2,
    "чт": 3, "чет": 3, "четверг": 3,
    "пт": 4, "пят": 4, "пятница": 4,
    "сб": 5, "суб": 5, "суббота": 5,
    "вс": 6, "вос": 6, "воскресенье": 6,
}

TIME_RE = re.compile(r"^([01]?\d|2[0-3])[:.]([0-5]\d)$")


def parse_weekday(token: str) -> int | None:
    return _DAY_ALIASES.get(token.strip().lower().rstrip("."))


def days_str(days) -> str:
    return ", ".join(WEEKDAYS[d] for d in sorted(days))


def parse_rub(text: str) -> int | None:
    """'500', '500 ₽', '1 500,50 руб' → копейки. None, если не число."""
    cleaned = re.sub(r"(₽|руб\.?|р\.?)$", "", text.strip().lower()).strip()
    cleaned = cleaned.replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if value < 0 or value != value.quantize(Decimal("0.01")):
        return None
    return int(value * 100)


def rub(kop: int) -> str:
    """400000 → '4 000 ₽', 50050 → '500,50 ₽'."""
    whole, frac = divmod(int(kop), 100)
    s = f"{whole:,}".replace(",", " ")
    return f"{s},{frac:02d} ₽" if frac else f"{s} ₽"
