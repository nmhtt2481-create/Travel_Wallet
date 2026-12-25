"""Тесты хранилища: схема, ограничения целостности, транзакции и параллельная запись."""

from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import transaction_service as ts
import wallet_service as ws
from conftest import ALICE
from database import SCHEMA_VERSION, TIMESTAMP_FORMAT, Database, day_start_utc, format_timestamp, now_str, parse_timestamp
from models import CARD, CASH

TABLES = {"users", "trips", "accounts", "transactions", "ledger_entries", "exchange_rates", "user_states"}
TS = "2026-01-01 00:00:00.000000"


def test_schema_is_created(db):
    with db.read() as conn:
        names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert TABLES <= names


def test_initialize_is_idempotent_and_creates_file(tmp_path):
    path = tmp_path / "nested" / "wallet.db"
    path.parent.mkdir()
    database = Database(path)
    database.initialize()
    database.initialize()
    with database.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    database.close()


def test_identifiers_are_never_reused(db, alice):
    """После удаления записи её номер не выдаётся снова: кнопка старого сообщения не укажет на новую запись."""
    with db.transaction() as conn:
        first = ws.create_trip(conn, alice, name="Китай", departure_country="Россия", destination_country="Китай",
                               home_currency="RUB", destination_currency="CNY", accounting_rate=Decimal("12.8"),
                               rate_source="api", accounts=[])
        ws.delete_trip(conn, alice, first)
        second = ws.create_trip(conn, alice, name="Турция", departure_country="Россия", destination_country="Турция",
                                home_currency="RUB", destination_currency="TRY", accounting_rate=Decimal("2.6"),
                                rate_source="api",
                                accounts=[ws.NewAccount("Наличные TRY", CASH, "TRY", 0)])
        old_account = ws.list_accounts(conn, second.id)[0]
        old_topup = ts.record_topup(conn, second, account=old_account, amount_minor=1000)
        old_reversal = ts.reverse_transaction(conn, second, old_topup.id)
        ws.delete_trip(conn, alice, second)
        third = ws.create_trip(conn, alice, name="Япония", departure_country="Россия", destination_country="Япония",
                               home_currency="RUB", destination_currency="JPY", accounting_rate=Decimal("0.55"),
                               rate_source="api",
                               accounts=[ws.NewAccount("Наличные JPY", CASH, "JPY", 0)])
        new_account = ws.list_accounts(conn, third.id)[0]
        new_topup = ts.record_topup(conn, third, account=new_account, amount_minor=1000)
        new_reversal = ts.reverse_transaction(conn, third, new_topup.id)
    assert third.id > second.id > first.id
    assert new_account.id > old_account.id
    assert new_topup.id > old_reversal.id > old_topup.id
    assert new_reversal.id > new_topup.id
    with db.read() as conn:
        assert [row["id"] for row in conn.execute("SELECT id FROM trips")] == [third.id]


OBSOLETE_SCHEMA = """
CREATE TABLE users (
    id                 INTEGER PRIMARY KEY,
    telegram_id        INTEGER NOT NULL UNIQUE,
    username           TEXT,
    active_trip_id     INTEGER REFERENCES trips(id) ON DELETE SET NULL,
    utc_offset_minutes INTEGER NOT NULL DEFAULT 0,
    created_at         TEXT NOT NULL
);
CREATE TABLE trips (
    id                   INTEGER PRIMARY KEY,
    user_id              INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name                 TEXT NOT NULL,
    departure_country    TEXT NOT NULL,
    destination_country  TEXT NOT NULL,
    home_currency        TEXT NOT NULL,
    destination_currency TEXT NOT NULL,
    accounting_rate      TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'active',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);
CREATE TABLE accounts (
    id              INTEGER PRIMARY KEY,
    trip_id         INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    name            TEXT NOT NULL,
    account_type    TEXT NOT NULL,
    currency        TEXT NOT NULL,
    initial_balance INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);
CREATE TABLE transactions (
    id                       INTEGER PRIMARY KEY,
    user_id                  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    trip_id                  INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    transaction_type         TEXT NOT NULL,
    amount                   INTEGER NOT NULL,
    currency                 TEXT NOT NULL,
    status                   TEXT NOT NULL DEFAULT 'posted',
    created_at               TEXT NOT NULL
);
CREATE TABLE ledger_entries (
    id             INTEGER PRIMARY KEY,
    transaction_id INTEGER NOT NULL REFERENCES transactions(id) ON DELETE CASCADE,
    account_id     INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    delta          INTEGER NOT NULL,
    currency       TEXT NOT NULL,
    created_at     TEXT NOT NULL
);
CREATE TABLE exchange_rates (
    id            INTEGER PRIMARY KEY,
    trip_id       INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    from_currency TEXT NOT NULL,
    to_currency   TEXT NOT NULL,
    rate          TEXT NOT NULL,
    created_at    TEXT NOT NULL
);
CREATE TABLE user_states (
    telegram_id   INTEGER PRIMARY KEY REFERENCES users(telegram_id) ON DELETE CASCADE,
    current_state TEXT NOT NULL,
    state_data    TEXT NOT NULL DEFAULT '{}',
    updated_at    TEXT NOT NULL
);
"""


def _obsolete_database(path) -> None:
    """Создаёт базу ранней сборки: та же структура без счётчиков идентификаторов, версия схемы 1."""
    raw = sqlite3.connect(path, isolation_level=None)
    try:
        raw.executescript(OBSOLETE_SCHEMA)
        raw.execute("PRAGMA user_version = 1")
    finally:
        raw.close()


def test_empty_database_of_obsolete_schema_is_upgraded(tmp_path):
    path = tmp_path / "wallet.db"
    _obsolete_database(path)
    database = Database(path)
    database.initialize()
    with database.read() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        sql = " ".join(row["sql"] for row in conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table'"))
        assert sql.count("AUTOINCREMENT") == 6
    database.close()


def test_obsolete_database_with_records_is_left_untouched(tmp_path):
    path = tmp_path / "wallet.db"
    _obsolete_database(path)
    raw = sqlite3.connect(path, isolation_level=None)
    raw.execute("INSERT INTO users (telegram_id, username, created_at) VALUES (101, 'alice', ?)", (TS,))
    raw.close()
    database = Database(path)
    with pytest.raises(RuntimeError, match="содержит записи"):
        database.initialize()
    with database.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    database.close()


def test_database_of_newer_schema_is_refused(tmp_path):
    path = tmp_path / "wallet.db"
    database = Database(path)
    database.initialize()
    database.close()
    raw = sqlite3.connect(path)
    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    raw.commit()
    raw.close()
    with pytest.raises(RuntimeError, match="более новой версией"):
        Database(path).initialize()


def test_file_database_uses_wal_and_wal_mode_survives_reconnect(tmp_path):
    database = Database(tmp_path / "wallet.db")
    database.initialize()
    with database.read() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    database.close()
    reopened = Database(tmp_path / "wallet.db")
    with reopened.read() as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    reopened.close()


def test_indexes_exist(db):
    with db.read() as conn:
        names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"idx_trips_user", "idx_accounts_trip", "idx_transactions_trip_time", "idx_ledger_account",
            "idx_rates_lookup"} <= names


def test_foreign_keys_are_enforced(db):
    with db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO accounts (trip_id, name, account_type, currency, initial_balance, created_at) "
            "VALUES (999, 'x', 'cash', 'USD', 0, ?)",
            (TS,),
        )


@pytest.mark.parametrize(
    "sql",
    [
        # отрицательный начальный остаток
        ("INSERT INTO accounts (trip_id, name, account_type, currency, initial_balance, created_at) "
         "VALUES (1, 'x', 'cash', 'USD', -1, '" + TS + "')"),
        # неизвестный тип счёта
        ("INSERT INTO accounts (trip_id, name, account_type, currency, initial_balance, created_at) "
         "VALUES (1, 'x', 'vault', 'USD', 0, '" + TS + "')"),
        # неизвестный статус путешествия
        ("INSERT INTO trips (user_id, name, departure_country, destination_country, home_currency, "
         "destination_currency, accounting_rate, status, created_at, updated_at) "
         "VALUES (1, 'x', 'A', 'B', 'USD', 'EUR', '1', 'paused', '" + TS + "', '" + TS + "')"),
        # неизвестный тип операции
        ("INSERT INTO transactions (user_id, trip_id, transaction_type, amount, currency, status, created_at) "
         "VALUES (1, 1, 'gift', 0, 'USD', 'posted', '" + TS + "')"),
        # отрицательная комиссия
        ("INSERT INTO transactions (user_id, trip_id, transaction_type, amount, currency, commission, status, created_at) "
         "VALUES (1, 1, 'expense', 0, 'USD', -5, 'posted', '" + TS + "')"),
        # нулевая проводка бессмысленна
        ("INSERT INTO ledger_entries (transaction_id, account_id, delta, currency, created_at) "
         "VALUES (1, 1, 0, 'USD', '" + TS + "')"),
    ],
)
def test_check_constraints(db, sql):
    with db.transaction() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(sql)


def test_rollback_on_exception(db):
    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            conn.execute(
                "INSERT INTO users (telegram_id, username, created_at) VALUES (?, ?, ?)", (1, "alice", TS)
            )
            raise RuntimeError("сбой посреди транзакции")
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_commit_persists(db):
    with db.transaction() as conn:
        conn.execute("INSERT INTO users (telegram_id, username, created_at) VALUES (?, ?, ?)", (1, "alice", TS))
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_nested_transaction_joins_the_outer_one(db):
    """Внутренний вызов не фиксирует ничего: откат внешней транзакции отменяет и его."""
    with pytest.raises(RuntimeError):
        with db.transaction() as conn:
            ws.get_or_create_user(conn, 1, "alice")
            with db.transaction() as inner:
                inner.execute("UPDATE users SET username = 'bob' WHERE telegram_id = 1")
            assert conn.in_transaction
            raise RuntimeError("откатываем всё")
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0


def test_read_scope_inside_transaction_reuses_it(db):
    with db.transaction() as conn:
        ws.get_or_create_user(conn, 1, "alice")
        with db.read() as same:
            assert same is conn
            assert same.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_financial_operation_requires_open_transaction(db, trip, accounts):
    conn = db._connect()
    with pytest.raises(RuntimeError):
        ts.record_topup(conn, trip, account=accounts["Наличные CNY"], amount_minor=100)


def test_deleting_user_cascades_states(db, alice):
    with db.transaction() as conn:
        conn.execute(
            "INSERT INTO user_states (telegram_id, current_state, state_data, updated_at) VALUES (?, 's', '{}', ?)",
            (ALICE, TS),
        )
        conn.execute("DELETE FROM users WHERE telegram_id = ?", (ALICE,))
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_states").fetchone()[0] == 0


def test_parallel_writers_on_file_database(tmp_path):
    database = Database(tmp_path / "parallel.db")
    database.initialize()

    def worker(worker_index: int) -> None:
        try:
            for index in range(25):
                with database.transaction() as conn:
                    conn.execute(
                        "INSERT INTO users (telegram_id, username, created_at) VALUES (?, ?, ?)",
                        (worker_index * 1000 + index, f"u{worker_index}", now_str()),
                    )
        finally:
            database.close()

    threads = [threading.Thread(target=worker, args=(number,)) for number in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    with database.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 100
    database.close()


# --- Время ------------------------------------------------------------------ #
def test_timestamps_sort_lexicographically():
    first = now_str()
    later = (parse_timestamp(first) + timedelta(seconds=1)).strftime(TIMESTAMP_FORMAT)
    assert first < later
    assert parse_timestamp(first).tzinfo == timezone.utc


def test_format_timestamp_applies_user_offset():
    assert format_timestamp("2026-12-25 10:30:00.000000", 480) == "25.12.2026 18:30"
    assert format_timestamp("2026-12-25 02:00:00.000000", -300) == "24.12.2026 21:00"
    assert format_timestamp("2026-12-25 10:30:00.000000", 0) == "25.12.2026 10:30"


def test_day_start_utc_respects_user_timezone():
    now = datetime(2026, 12, 25, 20, 30, tzinfo=timezone.utc)
    assert day_start_utc(480, now) == datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc)
    assert day_start_utc(0, now) == datetime(2026, 12, 25, 0, 0, tzinfo=timezone.utc)
    assert day_start_utc(-300, now) == datetime(2026, 12, 25, 5, 0, tzinfo=timezone.utc)


def test_trip_fixture_shape(trip, accounts):
    """Демо-кошелёк из ТЗ: 1 000 + 2 906,25 CNY и 40 000 RUB по курсу 12,8."""
    assert trip.name == "Китай" and trip.accounting_rate == Decimal("12.8")
    assert set(accounts) == {"Наличные CNY", "Карта CNY", "Карта RUB"}
    assert accounts["Карта CNY"].initial_balance == 290625
    assert accounts["Карта RUB"].account_type == CARD
    assert accounts["Наличные CNY"].account_type == CASH
