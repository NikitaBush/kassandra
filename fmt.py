"""Общие форматы: дни недели (0 = Пн), рубли ↔ копейки для людей."""
import re
from decimal import Decimal, InvalidOperation

WEEKDAYS = ["Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс"]
WEEKDAYS_ON = ["в понедельник", "во вторник", "в среду", "в четверг", "в пятницу", "в субботу", "в воскресенье"]
MONTHS_SHORT = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
MONTHS = ["январь", "февраль", "март", "апрель", "май", "июнь",
          "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def day_short(d) -> str:
    """date(2026, 12, 9) → 'Ср 9 дек'."""
    return f"{WEEKDAYS[d.weekday()]} {d.day} {MONTHS_SHORT[d.month - 1]}"


def month_title(month: str, current_year: int | None = None) -> str:
    """'2026-12' → 'декабрь' (или 'январь 2027', если год не текущий)."""
    y, m = int(month[:4]), int(month[5:7])
    return MONTHS[m - 1] if y == current_year else f"{MONTHS[m - 1]} {y}"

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


MAX_RUB = Decimal(1_000_000)        # больше — явно опечатка (100 000 000 коп.)


def parse_rub(text: str) -> int | None:
    """'500', '500 ₽', '1 500,50 руб' → копейки. None, если не число."""
    cleaned = re.sub(r"(₽|руб\.?|р\.?)$", "", text.strip().lower()).strip()
    cleaned = cleaned.replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        value = Decimal(cleaned)
        if not value.is_finite():                       # NaN, sNaN, Infinity
            return None
        if value < 0 or value > MAX_RUB or value != value.quantize(Decimal("0.01")):
            return None
    except InvalidOperation:
        return None
    return int(value * 100)


def rub(kop: int) -> str:
    """400000 → '4 000 ₽', 50050 → '500,50 ₽'."""
    whole, frac = divmod(int(kop), 100)
    s = f"{whole:,}".replace(",", " ")
    return f"{s},{frac:02d} ₽" if frac else f"{s} ₽"


def _acc_word(w: str) -> str:
    low = w.lower()
    if low.endswith("а"):
        return w[:-1] + "у"
    if low.endswith("я"):
        return w[:-1] + "ю"
    if low.endswith(("й", "ь")):
        return w[:-1] + "я"
    if low[-1:] in "бвгджзклмнпрстфхцчшщ":
        return w + "а"
    return w


def accusative(name: str) -> str:
    """Имя в винительном падеже: «за Машу», «за Лёшу», «за Ивана». Без словаря — по окончанию каждого слова."""
    return " ".join(_acc_word(w) for w in name.split())
