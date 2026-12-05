"""SQLite: подключение, применение schema.sql, запросы с параметрами `?`, журнал audit_log.

Все запросы — только через параметры `?`, без форматирования строк.
Соединение одно на процесс (check_same_thread=False) под общей блокировкой:
поллер платежей и потоки разбора будут писать параллельно с основным циклом.
"""
import json
import logging
import sqlite3
import threading
from pathlib import Path

import config

log = logging.getLogger(__name__)

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

_conn: sqlite3.Connection | None = None
_lock = threading.RLock()


def init(path: str | None = None) -> None:
    """Открывает БД и применяет схему (идемпотентно: CREATE ... IF NOT EXISTS)."""
    global _conn
    with _lock:
        if _conn is not None:
            return
        conn = sqlite3.connect(path or config.DB_PATH, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
        _migrate(conn)
        _conn = conn
        log.info("БД готова: %s, таблиц: %d", path or config.DB_PATH, len(tables()))


# Колонки, добавленные после первого запуска: CREATE IF NOT EXISTS старую таблицу не меняет.
MIGRATIONS = [
    ("payments", "save_requested", "INTEGER NOT NULL DEFAULT 0 CHECK (save_requested IN (0, 1))"),
]


def _migrate(conn: sqlite3.Connection) -> None:
    for table, column, decl in MIGRATIONS:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
            log.info("Миграция: %s.%s", table, column)


def kv_get(key: str, default: str | None = None) -> str | None:
    row = one("SELECT value FROM kv WHERE key = ?", (key,))
    return row["value"] if row else default


def kv_set(key: str, value) -> None:
    run("INSERT INTO kv (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, str(value)))


def mark_processed(chat_id: int, message_id: int) -> bool:
    """True — сообщение видим впервые (и теперь оно отмечено); False — уже разбирали."""
    return bool(run("INSERT OR IGNORE INTO processed_messages (chat_id, message_id) VALUES (?, ?)",
                    (chat_id, message_id)))


def _c() -> sqlite3.Connection:
    if _conn is None:
        init()
    return _conn


def q(sql: str, params: tuple | list = ()) -> list[sqlite3.Row]:
    """SELECT → список строк."""
    with _lock:
        return _c().execute(sql, params).fetchall()


def one(sql: str, params: tuple | list = ()) -> sqlite3.Row | None:
    """SELECT → первая строка или None."""
    with _lock:
        return _c().execute(sql, params).fetchone()


def run(sql: str, params: tuple | list = ()) -> int:
    """INSERT → lastrowid (0, если INSERT OR IGNORE ничего не вставил); UPDATE/DELETE → число строк."""
    with _lock:
        cur = _c().execute(sql, params)
        if sql.lstrip().upper().startswith("INSERT"):
            return cur.lastrowid if cur.rowcount > 0 else 0
        return cur.rowcount


class transaction:
    """with db.transaction(): ... — несколько запросов атомарно."""

    def __enter__(self):
        _lock.acquire()
        _c().execute("BEGIN IMMEDIATE")
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            _c().execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            _lock.release()
        return False


def audit(action: str, section_id: int | None = None, actor_tg_id: int | None = None,
          details: dict | None = None) -> int:
    """Запись в audit_log. actor_tg_id=None — система (поллер, агент). details → JSON."""
    payload = None if details is None else json.dumps(details, ensure_ascii=False, default=str)
    return run(
        "INSERT INTO audit_log (section_id, actor_tg_id, action, details) VALUES (?, ?, ?, ?)",
        (section_id, actor_tg_id, action, payload),
    )


def tables() -> list[str]:
    rows = _c().execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()
    return [r["name"] for r in rows]


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init()
    for name in tables():
        print(name)
