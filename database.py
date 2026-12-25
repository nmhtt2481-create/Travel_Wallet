"""SQLite-хранилище Travel Wallet: схема, подключения и транзакции.

Правила хранения
----------------
* Суммы — целые числа в минорных единицах валюты (копейки, центы); курсы —
  строки с записью ``Decimal``. Вещественных типов в денежных колонках нет.
* Остаток счёта не хранится: он равен ``accounts.initial_balance`` плюс сумма
  проводок ``ledger_entries`` по счёту.
* Изменить остаток можно только проводкой внутри транзакции; отмена операции —
  обратная проводка, а не удаление записи.
* Каждое подключение принадлежит одному потоку. Запись выполняется в
  ``BEGIN IMMEDIATE``: проверка остатка и проводка образуют единый шаг, поэтому
  одновременные операции не могут уйти в минус.
* Идентификаторы записей выдаются счётчиками ``AUTOINCREMENT`` и никогда не
  используются повторно: кнопка старого сообщения не сможет указать на новую запись.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from typing import Iterator

TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
SCHEMA_VERSION = 2

#: Все таблицы в порядке удаления (сначала дочерние) — для перехода между версиями схемы.
DATA_TABLES = (
    "user_states", "ledger_entries", "transactions", "exchange_rates", "accounts", "trips", "users",
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    telegram_id        INTEGER NOT NULL UNIQUE,
    username           TEXT,
    active_trip_id     INTEGER REFERENCES trips(id) ON DELETE SET NULL,
    utc_offset_minutes INTEGER NOT NULL DEFAULT 0 CHECK (utc_offset_minutes BETWEEN -720 AND 840),
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trips (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name                 TEXT NOT NULL,
    departure_country    TEXT NOT NULL,
    destination_country  TEXT NOT NULL,
    home_currency        TEXT NOT NULL,
    destination_currency TEXT NOT NULL,
    -- сколько единиц домашней валюты дают за 1 единицу валюты назначения
    accounting_rate      TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'completed')),
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_trips_user ON trips(user_id, status);

CREATE TABLE IF NOT EXISTS accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id         INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    account_type    TEXT NOT NULL CHECK (account_type IN ('cash', 'card', 'other')),
    currency        TEXT NOT NULL,
    initial_balance INTEGER NOT NULL DEFAULT 0 CHECK (initial_balance >= 0),
    created_at      TEXT NOT NULL,
    UNIQUE (trip_id, name)
);
CREATE INDEX IF NOT EXISTS idx_accounts_trip ON accounts(trip_id);

-- Финансовые операции. amount/currency — основная сумма; source_* и destination_*
-- — фактические списание и зачисление; home_amount — эквивалент в домашней валюте
-- на момент операции (исторические записи при изменении курса не пересчитываются).
CREATE TABLE IF NOT EXISTS transactions (
    id                       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id                  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    trip_id                  INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    transaction_type         TEXT NOT NULL CHECK (transaction_type IN
                                 ('expense', 'topup', 'exchange', 'transfer', 'reversal', 'rate_change')),
    amount                   INTEGER NOT NULL CHECK (amount >= 0),
    currency                 TEXT NOT NULL,
    source_account_id        INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
    source_amount            INTEGER CHECK (source_amount IS NULL OR source_amount > 0),
    source_currency          TEXT,
    destination_account_id   INTEGER REFERENCES accounts(id) ON DELETE CASCADE,
    destination_amount       INTEGER CHECK (destination_amount IS NULL OR destination_amount > 0),
    destination_currency     TEXT,
    rate_from_currency       TEXT,
    rate_to_currency         TEXT,
    exchange_rate            TEXT,
    previous_rate            TEXT,
    home_amount              INTEGER,
    commission               INTEGER NOT NULL DEFAULT 0 CHECK (commission >= 0),
    comment                  TEXT,
    status                   TEXT NOT NULL DEFAULT 'posted'
                             CHECK (status IN ('posted', 'reversed')),
    created_at               TEXT NOT NULL,
    -- на исходной операции: ссылка на её отмену; на отмене: ссылка на исходную
    reversed_transaction_id  INTEGER REFERENCES transactions(id),
    reverses_transaction_id  INTEGER REFERENCES transactions(id),
    idempotency_key          TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_transactions_trip_time ON transactions(trip_id, created_at);
CREATE INDEX IF NOT EXISTS idx_transactions_trip_type ON transactions(trip_id, transaction_type);
CREATE INDEX IF NOT EXISTS idx_transactions_user ON transactions(user_id);

-- Проводки: по одной строке на каждое изменение остатка счёта.
CREATE TABLE IF NOT EXISTS ledger_entries (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
    account_id     INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    delta          INTEGER NOT NULL CHECK (delta <> 0),
    currency       TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ledger_account ON ledger_entries(account_id);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ledger_entry
    ON ledger_entries(transaction_id, account_id, delta);

-- История курсов путешествия: 1 from_currency = rate to_currency.
CREATE TABLE IF NOT EXISTS exchange_rates (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    trip_id       INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    from_currency TEXT NOT NULL,
    to_currency   TEXT NOT NULL,
    rate          TEXT NOT NULL,
    source        TEXT NOT NULL CHECK (source IN ('api', 'manual')),
    created_at    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_rates_lookup
    ON exchange_rates(trip_id, from_currency, to_currency, created_at);

-- Этап диалога пользователя; переживает перезапуск бота.
CREATE TABLE IF NOT EXISTS user_states (
    telegram_id   INTEGER PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    current_state TEXT NOT NULL,
    state_data    TEXT NOT NULL DEFAULT '{}',
    updated_at    TEXT NOT NULL
);
"""


def utc_now() -> datetime:
    """Текущее время в UTC (функция-параметр для тестов)."""
    return datetime.now(timezone.utc)


def now_str() -> str:
    """Время в UTC строкой, которая корректно сортируется и сравнивается лексикографически."""
    return utc_now().strftime(TIMESTAMP_FORMAT)


def parse_timestamp(value: str) -> datetime:
    return datetime.strptime(value, TIMESTAMP_FORMAT).replace(tzinfo=timezone.utc)


def format_timestamp(value: str, utc_offset_minutes: int = 0) -> str:
    """Время операции в часовом поясе пользователя: ``25.12.2026 14:30``."""
    local = parse_timestamp(value) + timedelta(minutes=utc_offset_minutes)
    return local.strftime("%d.%m.%Y %H:%M")


def day_start_utc(utc_offset_minutes: int = 0, now: datetime | None = None) -> datetime:
    """Начало текущих суток в часовом поясе пользователя, переведённое в UTC."""
    shift = timedelta(minutes=utc_offset_minutes)
    local = (now or utc_now()) + shift
    return local.replace(hour=0, minute=0, second=0, microsecond=0) - shift


class Database:
    """Подключения к SQLite с потокобезопасными транзакциями.

    ``path=":memory:"`` создаёт одну общую базу в памяти под блокировкой —
    удобно для тестов. Для файла каждое подключение принадлежит своему потоку.
    Методы :meth:`transaction` и :meth:`read` вложены безопасно: внутренний вызов
    присоединяется к уже открытой транзакции.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = os.fspath(path)
        self._is_memory = self.path == ":memory:"
        self._local = threading.local()
        self._shared: sqlite3.Connection | None = None
        self._shared_lock = threading.RLock()

    # --- подключение ------------------------------------------------------- #
    def initialize(self) -> None:
        """Создаёт схему в новой базе и переводит базу ранней сборки на текущую версию схемы."""
        conn = self._connect()
        if not self._is_memory:
            conn.execute("PRAGMA journal_mode = WAL")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            return
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"База данных создана более новой версией программы (схема v{version}, "
                f"эта версия рассчитана на v{SCHEMA_VERSION}). Обновите бота."
            )
        if version:
            self._discard_obsolete_schema(conn)
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _discard_obsolete_schema(self, conn: sqlite3.Connection) -> None:
        """Удаляет схему ранней сборки перед созданием текущей.

        Допустимо только для пустой базы: записи между версиями схемы не переносятся,
        поэтому база с данными не трогается — программа сообщает о необходимости ручного перехода.
        """
        existing = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in DATA_TABLES:
            if table in existing and conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]:
                raise RuntimeError(
                    "База данных создана ранней сборкой бота и содержит записи. Автоматический переход "
                    "на новую схему не выполняется, чтобы не потерять данные: скопируйте файл базы "
                    "и обратитесь к разработчику."
                )
        for table in DATA_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")

    def _connect(self) -> sqlite3.Connection:
        if self._is_memory:
            if self._shared is None:
                conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
                self._shared = self._configure(conn)
            return self._shared
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, isolation_level=None, timeout=30)
            self._local.conn = self._configure(conn)
        return conn

    @staticmethod
    def _configure(conn: sqlite3.Connection) -> sqlite3.Connection:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    def close(self) -> None:
        """Закрывает подключение текущего потока (и общее подключение in-memory базы)."""
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None
        if self._shared is not None:
            self._shared.close()
            self._shared = None

    # --- транзакции -------------------------------------------------------- #
    @contextmanager
    def _scope(self, begin: str) -> Iterator[sqlite3.Connection]:
        guard = self._shared_lock if self._is_memory else nullcontext()
        with guard:
            conn = self._connect()
            depth = getattr(self._local, "depth", 0)
            if depth == 0:
                conn.execute(begin)
            self._local.depth = depth + 1
            try:
                yield conn
            except BaseException:
                self._local.depth = depth
                if depth == 0:
                    conn.execute("ROLLBACK")
                raise
            else:
                self._local.depth = depth
                if depth == 0:
                    conn.execute("COMMIT")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Транзакция записи: ``BEGIN IMMEDIATE`` захватывает блокировку сразу."""
        with self._scope("BEGIN IMMEDIATE") as conn:
            yield conn

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """Согласованное чтение нескольких запросов без захвата записи."""
        with self._scope("BEGIN") as conn:
            yield conn
