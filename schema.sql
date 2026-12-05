-- Кассандра: схема БД.
-- Деньги — в копейках (INTEGER). Даты — 'YYYY-MM-DD', месяцы — 'YYYY-MM'.
-- Дни недели: 0 = Пн ... 6 = Вс. Флаги — INTEGER 0/1.

PRAGMA foreign_keys = ON;

-- Клиент = секция: свой чат, владелец, цены, правило пропусков, свой магазин ЮKassa.
CREATE TABLE IF NOT EXISTS sections (
    id            INTEGER PRIMARY KEY,
    title         TEXT    NOT NULL,
    chat_id       INTEGER NOT NULL UNIQUE,
    owner_tg_id   INTEGER NOT NULL,
    billing_mode  TEXT    NOT NULL DEFAULT 'per_session' CHECK (billing_mode IN ('per_session', 'monthly')),
    price_kop     INTEGER NOT NULL DEFAULT 0 CHECK (price_kop >= 0),   -- за занятие или за месяц
    skip_warned   INTEGER NOT NULL DEFAULT 1 CHECK (skip_warned IN (0, 1)),   -- вычитать пропуск с предупреждением
    skip_unwarned INTEGER NOT NULL DEFAULT 0 CHECK (skip_unwarned IN (0, 1)), -- вычитать без предупреждения (по умолчанию)
    yk_shop_id    TEXT,
    mcp_token_env TEXT    NOT NULL DEFAULT 'YOOKASSA_MCP_TOKEN',          -- имя переменной с MCP-токеном
    created_at    TEXT    NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS schedule (
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    weekday    INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    start_time TEXT    NOT NULL CHECK (start_time GLOB '[0-2][0-9]:[0-5][0-9]'),
    PRIMARY KEY (section_id, weekday)
);

CREATE TABLE IF NOT EXISTS cancellations (
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    day        TEXT    NOT NULL,
    reason     TEXT,
    PRIMARY KEY (section_id, day)
);

CREATE TABLE IF NOT EXISTS members (
    id         INTEGER PRIMARY KEY,
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    name       TEXT    NOT NULL,
    price_kop  INTEGER CHECK (price_kop IS NULL OR price_kop >= 0),    -- NULL → цена секции
    active     INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1))
);

CREATE TABLE IF NOT EXISTS member_days (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    weekday   INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
    PRIMARY KEY (member_id, weekday)
);

-- Приглашение родителя: deep link t.me/<bot>?start=i<code>.
CREATE TABLE IF NOT EXISTS invites (
    code       TEXT    PRIMARY KEY,
    member_id  INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    created_at TEXT    NOT NULL DEFAULT (datetime('now'))
);

-- Родитель ↔ ребёнок. Родитель отмечает только своих детей.
CREATE TABLE IF NOT EXISTS guardians (
    member_id INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    tg_id     INTEGER NOT NULL,
    name      TEXT,
    phone     TEXT,                                   -- цифры без '+', для чеков
    email     TEXT,
    linked_at TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (member_id, tg_id)
);

-- Пропуски: один на ребёнка и дату.
CREATE TABLE IF NOT EXISTS absences (
    member_id    INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    day          TEXT    NOT NULL,
    warned       INTEGER NOT NULL DEFAULT 0 CHECK (warned IN (0, 1)),
    source       TEXT    NOT NULL DEFAULT 'chat' CHECK (source IN ('chat', 'coach', 'roll')),
    coach_status TEXT    CHECK (coach_status IN ('present', 'absent')),
    counted      INTEGER CHECK (counted IN (0, 1)),   -- решение тренера по пропуску без предупреждения
    reason       TEXT,
    tg_msg_id    INTEGER,
    created_by   INTEGER,
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (member_id, day)
);

-- Счёт за месяц. После approved строки не меняются.
CREATE TABLE IF NOT EXISTS bills (
    id          INTEGER PRIMARY KEY,
    section_id  INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    month       TEXT    NOT NULL CHECK (month GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]'),
    status      TEXT    NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'approved', 'sent')),
    approved_by INTEGER,
    approved_at TEXT,
    UNIQUE (section_id, month)
);

CREATE TABLE IF NOT EXISTS bill_lines (
    bill_id    INTEGER NOT NULL REFERENCES bills(id) ON DELETE CASCADE,
    member_id  INTEGER NOT NULL REFERENCES members(id),
    sessions   INTEGER NOT NULL CHECK (sessions >= 0),
    skips      INTEGER NOT NULL DEFAULT 0 CHECK (skips >= 0 AND skips <= sessions),
    price_kop  INTEGER NOT NULL CHECK (price_kop >= 0),
    amount_kop INTEGER NOT NULL CHECK (amount_kop >= 0),
    breakdown  TEXT    CHECK (breakdown IS NULL OR json_valid(breakdown)),
    PRIMARY KEY (bill_id, member_id)
);

-- Сборы денег.
CREATE TABLE IF NOT EXISTS collections (
    id           INTEGER PRIMARY KEY,
    section_id   INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    title        TEXT    NOT NULL,
    amount_kop   INTEGER NOT NULL CHECK (amount_kop > 0),   -- с человека
    deadline     TEXT,
    status       TEXT    NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'approved', 'closed', 'rejected')),
    proposed_msg INTEGER,                                    -- tg message_id исходного сообщения
    approved_by  INTEGER,
    message_id   INTEGER                                     -- сообщение-отчёт в группе
);

-- Платежи ЮKassa: отдельный на каждого ребёнка и основание (счёт или сбор).
CREATE TABLE IF NOT EXISTS payments (
    id          INTEGER PRIMARY KEY,
    kind        TEXT    NOT NULL CHECK (kind IN ('bill', 'collection')),
    ref_id      INTEGER NOT NULL,                            -- bills.id или collections.id
    member_id   INTEGER NOT NULL REFERENCES members(id),
    payer_tg_id INTEGER,
    yk_id       TEXT    UNIQUE,                              -- NULL, пока MCP не ответил
    amount_kop  INTEGER NOT NULL CHECK (amount_kop > 0),
    url         TEXT,
    status      TEXT    NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'waiting_for_capture', 'succeeded', 'canceled')),
    paid_kop    INTEGER NOT NULL DEFAULT 0 CHECK (paid_kop >= 0),
    autopay     INTEGER NOT NULL DEFAULT 0 CHECK (autopay IN (0, 1)),
    save_requested INTEGER NOT NULL DEFAULT 0 CHECK (save_requested IN (0, 1)),  -- шли с save_payment_method='required'
    created_at  TEXT    NOT NULL DEFAULT (datetime('now')),
    updated_at  TEXT    NOT NULL DEFAULT (datetime('now'))
);
-- MCP без идемпотентности: повторное нажатие упирается в индекс → та же ссылка.
CREATE UNIQUE INDEX IF NOT EXISTS one_active_payment
    ON payments (kind, ref_id, member_id) WHERE status <> 'canceled';

-- Сохранённые карты для автоплатежа.
CREATE TABLE IF NOT EXISTS saved_methods (
    member_id    INTEGER NOT NULL REFERENCES members(id) ON DELETE CASCADE,
    payer_tg_id  INTEGER NOT NULL,
    yk_method_id TEXT    NOT NULL,
    title        TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    created_at   TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (member_id, payer_tg_id)
);

-- Возвраты: только после ✅ тренера.
CREATE TABLE IF NOT EXISTS refunds (
    id           INTEGER PRIMARY KEY,
    payment_id   INTEGER NOT NULL REFERENCES payments(id),
    amount_kop   INTEGER NOT NULL CHECK (amount_kop > 0),
    reason       TEXT,
    status       TEXT    NOT NULL DEFAULT 'proposed'
                 CHECK (status IN ('proposed', 'approved', 'done', 'rejected', 'failed')),
    approved_by  INTEGER,
    yk_refund_id TEXT    UNIQUE
);

-- Предложения агента тренеру: одно на событие.
CREATE TABLE IF NOT EXISTS proposals (
    id         INTEGER PRIMARY KEY,
    section_id INTEGER NOT NULL REFERENCES sections(id) ON DELETE CASCADE,
    kind       TEXT    NOT NULL,                             -- remind | refund | autopay | ...
    ref        TEXT    NOT NULL,                             -- ключ события
    status     TEXT    NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'approved', 'rejected', 'done')),
    created_at TEXT    NOT NULL DEFAULT (datetime('now')),
    UNIQUE (section_id, kind, ref)
);

-- Журнал каждого изменения.
CREATE TABLE IF NOT EXISTS audit_log (
    id          INTEGER PRIMARY KEY,
    at          TEXT    NOT NULL DEFAULT (datetime('now')),
    section_id  INTEGER,
    actor_tg_id INTEGER,                                     -- NULL = система (поллер, агент)
    action      TEXT    NOT NULL,
    details     TEXT    CHECK (details IS NULL OR json_valid(details))
);

-- Журнал ответов LLM — без текста сообщений.
CREATE TABLE IF NOT EXISTS llm_log (
    id         INTEGER PRIMARY KEY,
    at         TEXT    NOT NULL DEFAULT (datetime('now')),
    chat_id    INTEGER,
    tg_msg_id  INTEGER,
    raw_json   TEXT,
    action     TEXT,
    latency_ms INTEGER
);

CREATE INDEX IF NOT EXISTS idx_members_section ON members (section_id);
CREATE INDEX IF NOT EXISTS idx_guardians_tg    ON guardians (tg_id);
CREATE INDEX IF NOT EXISTS idx_payments_status ON payments (status);
CREATE INDEX IF NOT EXISTS idx_audit_section   ON audit_log (section_id, at);

-- После ✅ тренера строки счёта не меняются: правки — только отдельной корректировкой.
CREATE TRIGGER IF NOT EXISTS bill_lines_frozen_insert BEFORE INSERT ON bill_lines
WHEN (SELECT status FROM bills WHERE id = NEW.bill_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'bill is approved: lines are frozen'); END;

CREATE TRIGGER IF NOT EXISTS bill_lines_frozen_update BEFORE UPDATE ON bill_lines
WHEN (SELECT status FROM bills WHERE id = OLD.bill_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'bill is approved: lines are frozen'); END;

CREATE TRIGGER IF NOT EXISTS bill_lines_frozen_delete BEFORE DELETE ON bill_lines
WHEN (SELECT status FROM bills WHERE id = OLD.bill_id) <> 'draft'
BEGIN SELECT RAISE(ABORT, 'bill is approved: lines are frozen'); END;

-- Состояние бота: ключ → значение (tg_offset — последний обработанный update_id).
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Уже разобранные сообщения: после перезапуска Telegram может прислать их снова.
CREATE TABLE IF NOT EXISTS processed_messages (
    chat_id    INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    at         TEXT    NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (chat_id, message_id)
);
