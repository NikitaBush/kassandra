"""Настройки из .env (и переменных окружения). Без внешних библиотек.

Переменные окружения имеют приоритет над .env. Значения нигде не печатаются.
"""
import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def _load_env(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


_load_env(ENV_PATH)

TG_TOKEN = os.environ.get("TG_TOKEN", "")
YOOKASSA_MCP_URL = os.environ.get("YOOKASSA_MCP_URL", "https://mcp.yookassa.ru/hackathon")
YOOKASSA_MCP_TOKEN = os.environ.get("YOOKASSA_MCP_TOKEN", "")
YOOKASSA_SHOP_ID = os.environ.get("YOOKASSA_SHOP_ID", "")
DB_PATH = os.environ.get("DB_PATH", str(BASE_DIR / "kassandra.db"))


def require(*names: str) -> None:
    """Падает с понятным сообщением, если обязательная переменная пуста."""
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"Не заданы переменные: {', '.join(missing)} — заполните .env (см. .env.example)")


def env(name: str, default: str = "") -> str:
    """Чтение произвольной переменной (например, MCP-токен секции по sections.mcp_token_env)."""
    return os.environ.get(name, default)
