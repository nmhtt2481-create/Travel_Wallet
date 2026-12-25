"""Пользователи, путешествия, счета, остатки и курсы — без финансовых проводок.

Все функции принимают подключение ``conn``; изменяющие вызываются внутри
транзакции вызывающего кода (см. :mod:`transaction_service` и :mod:`dialog`).
Доступ к путешествиям и счетам всегда проверяется по владельцу: запросы
содержат ``user_id``, поэтому чужие данные не читаются и не меняются.
"""

from __future__ import annotations

import sqlite3
from collections import deque
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping, Sequence

import current_api
import currency_service as money
from database import now_str
from models import ACCOUNT_TYPES, TRIP_ACTIVE, TRIP_COMPLETED, Account, Trip, User

MAX_TRIP_NAME = 48
MAX_ACCOUNT_NAME = 32

RATE_API = "api"
RATE_MANUAL = "manual"
RATE_SOURCES = (RATE_API, RATE_MANUAL)


class WalletError(Exception):
    """Ошибка с текстом, который можно показать пользователю."""


class NotFoundError(WalletError):
    """Запись не найдена или не принадлежит текущему пользователю."""


def rate_text(rate: Decimal) -> str:
    """Курс для записи в базу — без экспоненты, без потери точности."""
    return format(rate, "f")


def _validated_currency(currency: str) -> str:
    try:
        return current_api.validate_currency(currency)
    except current_api.InvalidCurrencyError as exc:
        raise WalletError(str(exc)) from None


# --- Пользователи ----------------------------------------------------------- #
def get_or_create_user(conn: Any, telegram_id: int, username: str | None) -> User:
    """Возвращает пользователя по ``telegram_id``, создавая его при первом обращении."""
    row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
    if row is None:
        conn.execute(
            "INSERT OR IGNORE INTO users (telegram_id, username, created_at) VALUES (?, ?, ?)",
            (telegram_id, username, now_str()),
        )
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
    elif username != row["username"]:
        conn.execute("UPDATE users SET username = ? WHERE id = ?", (username, row["id"]))
        row = conn.execute("SELECT * FROM users WHERE telegram_id = ?", (telegram_id,)).fetchone()
    return User.from_row(row)


def set_utc_offset(conn: Any, user: User, minutes: int) -> User:
    """Задаёт часовой пояс пользователя (смещение от UTC в минутах)."""
    if not -720 <= minutes <= 840:
        raise WalletError("Неверный часовой пояс.")
    conn.execute("UPDATE users SET utc_offset_minutes = ? WHERE id = ?", (minutes, user.id))
    return User(user.id, user.telegram_id, user.username, user.active_trip_id, minutes, user.created_at)


# --- Путешествия ----------------------------------------------------------- #
@dataclass(frozen=True)
class NewAccount:
    """Счёт, создаваемый вместе с путешествием."""

    name: str
    account_type: str
    currency: str
    balance: int = 0


def create_trip(
    conn: Any,
    user: User,
    *,
    name: str,
    departure_country: str,
    destination_country: str,
    home_currency: str,
    destination_currency: str,
    accounting_rate: Decimal,
    rate_source: str,
    accounts: Sequence[NewAccount] = (),
) -> Trip:
    """Создаёт путешествие, его счета и делает путешествие текущим."""
    accounting_rate = Decimal(accounting_rate)
    if accounting_rate <= 0:
        raise WalletError("Курс должен быть положительным числом.")
    if rate_source not in RATE_SOURCES:
        raise ValueError(f"Неизвестный источник курса: {rate_source}")
    clean_name = money.clean_text(name, MAX_TRIP_NAME)
    if not clean_name:
        raise WalletError("Название путешествия не может быть пустым.")
    home = _validated_currency(home_currency)
    destination = _validated_currency(destination_currency)
    timestamp = now_str()
    cursor = conn.execute(
        """INSERT INTO trips (user_id, name, departure_country, destination_country,
               home_currency, destination_currency, accounting_rate, status, created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            user.id,
            clean_name,
            departure_country,
            destination_country,
            home,
            destination,
            rate_text(accounting_rate),
            TRIP_ACTIVE,
            timestamp,
            timestamp,
        ),
    )
    trip_id = cursor.lastrowid
    save_rate(
        conn,
        trip_id,
        destination,
        home,
        accounting_rate,
        rate_source,
        created_at=timestamp,
    )
    for account in accounts:
        create_account(
            conn,
            trip_id,
            name=account.name,
            account_type=account.account_type,
            currency=account.currency,
            initial_balance=account.balance,
        )
    conn.execute("UPDATE users SET active_trip_id = ? WHERE id = ?", (trip_id, user.id))
    trip = get_trip(conn, user.id, trip_id)
    assert trip is not None
    return trip


def get_trip(conn: Any, user_id: int, trip_id: int | None) -> Trip | None:
    """Путешествие пользователя или ``None``."""
    if trip_id is None:
        return None
    row = conn.execute("SELECT * FROM trips WHERE id = ? AND user_id = ?", (trip_id, user_id)).fetchone()
    return Trip.from_row(row) if row else None


def require_trip(conn: Any, user_id: int, trip_id: int | None) -> Trip:
    trip = get_trip(conn, user_id, trip_id)
    if trip is None:
        raise NotFoundError("Путешествие не найдено.")
    return trip


def list_trips(conn: Any, user_id: int) -> list[Trip]:
    """Путешествия пользователя: сначала активные, затем завершённые; внутри — по времени изменения."""
    rows = conn.execute(
        "SELECT * FROM trips WHERE user_id = ? ORDER BY status, updated_at DESC, id DESC",
        (user_id,),
    ).fetchall()
    return [Trip.from_row(row) for row in rows]


def active_trip(conn: Any, user: User) -> Trip | None:
    """Текущее путешествие пользователя — читается из базы, а не из переданного объекта.

    Объект ``User`` в памяти может устареть (например, сразу после создания
    путешествия), поэтому указатель берётся из таблицы пользователей.
    """
    row = conn.execute(
        "SELECT t.* FROM trips t JOIN users u ON u.active_trip_id = t.id WHERE u.id = ?",
        (user.id,),
    ).fetchone()
    return Trip.from_row(row) if row else None


def activate_trip(conn: Any, user: User, trip_id: int) -> Trip:
    """Делает активное путешествие текущим."""
    trip = require_trip(conn, user.id, trip_id)
    if not trip.is_active:
        raise WalletError("Путешествие завершено. Сначала возобновите его.")
    conn.execute("UPDATE users SET active_trip_id = ? WHERE id = ?", (trip.id, user.id))
    return trip


def finish_trip(conn: Any, user: User, trip: Trip) -> None:
    """Завершает путешествие; если оно было текущим — сбрасывает выбор."""
    conn.execute(
        "UPDATE trips SET status = ?, updated_at = ? WHERE id = ? AND user_id = ?",
        (TRIP_COMPLETED, now_str(), trip.id, user.id),
    )
    conn.execute(
        "UPDATE users SET active_trip_id = NULL WHERE id = ? AND active_trip_id = ?",
        (user.id, trip.id),
    )


def resume_trip(conn: Any, user: User, trip: Trip) -> None:
    """Возобновляет завершённое путешествие и делает его текущим."""
    conn.execute(
        "UPDATE trips SET status = ?, updated_at = ? WHERE id = ? AND user_id = ?",
        (TRIP_ACTIVE, now_str(), trip.id, user.id),
    )
    conn.execute("UPDATE users SET active_trip_id = ? WHERE id = ?", (trip.id, user.id))


def rename_trip(conn: Any, trip: Trip, name: str) -> None:
    clean_name = money.clean_text(name, MAX_TRIP_NAME)
    if not clean_name:
        raise WalletError("Название путешествия не может быть пустым.")
    conn.execute(
        "UPDATE trips SET name = ?, updated_at = ? WHERE id = ?", (clean_name, now_str(), trip.id)
    )


def delete_trip(conn: Any, user: User, trip: Trip) -> None:
    """Удаляет путешествие вместе со счетами, операциями и историей курсов."""
    conn.execute("DELETE FROM trips WHERE id = ? AND user_id = ?", (trip.id, user.id))


# --- Счета ------------------------------------------------------------------ #
def create_account(
    conn: Any,
    trip_id: int,
    *,
    name: str | None,
    account_type: str,
    currency: str,
    initial_balance: int = 0,
) -> Account:
    """Создаёт счёт путешествия с неотрицательным начальным остатком."""
    if account_type not in ACCOUNT_TYPES:
        raise WalletError("Неизвестный тип счёта.")
    if isinstance(initial_balance, bool) or not isinstance(initial_balance, int):
        raise WalletError("Начальный остаток должен быть целым числом в минорных единицах.")
    if initial_balance < 0:
        raise WalletError("Начальный остаток не может быть отрицательным.")
    code = _validated_currency(currency)
    clean_name = money.clean_text(name, MAX_ACCOUNT_NAME) or money.default_account_name(
        account_type, code
    )
    try:
        cursor = conn.execute(
            """INSERT INTO accounts (trip_id, name, account_type, currency, initial_balance, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (trip_id, clean_name, account_type, code, initial_balance, now_str()),
        )
    except sqlite3.IntegrityError:
        raise WalletError(f"Счёт «{clean_name}» уже есть в этом путешествии.") from None
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return Account.from_row(row)


def get_account(conn: Any, user_id: int, account_id: int | None) -> Account | None:
    """Счёт пользователя или ``None`` (чужие счета не возвращаются)."""
    if account_id is None:
        return None
    row = conn.execute(
        "SELECT a.* FROM accounts a JOIN trips t ON t.id = a.trip_id WHERE a.id = ? AND t.user_id = ?",
        (account_id, user_id),
    ).fetchone()
    return Account.from_row(row) if row else None


def require_account(conn: Any, user_id: int, account_id: int | None) -> Account:
    account = get_account(conn, user_id, account_id)
    if account is None:
        raise NotFoundError("Счёт не найден.")
    return account


def list_accounts(conn: Any, trip_id: int) -> list[Account]:
    """Счета путешествия: по валютам; внутри валюты — наличные, карты, прочее."""
    rows = conn.execute(
        """SELECT * FROM accounts WHERE trip_id = ?
           ORDER BY currency,
                    CASE account_type WHEN 'cash' THEN 1 WHEN 'card' THEN 2 ELSE 3 END,
                    name, id""",
        (trip_id,),
    ).fetchall()
    return [Account.from_row(row) for row in rows]


def account_balance(conn: Any, account_id: int) -> int:
    """Остаток счёта: начальный остаток плюс сумма всех проводок."""
    row = conn.execute(
        """SELECT a.initial_balance + COALESCE(
                  (SELECT SUM(e.delta) FROM ledger_entries e WHERE e.account_id = a.id), 0) AS balance
           FROM accounts a WHERE a.id = ?""",
        (account_id,),
    ).fetchone()
    if row is None:
        raise NotFoundError("Счёт не найден.")
    return row["balance"]


def trip_balances(conn: Any, trip_id: int) -> dict[int, int]:
    """Остатки всех счетов путешествия: ``{account_id: balance}``."""
    rows = conn.execute(
        """SELECT a.id AS account_id, a.initial_balance + COALESCE(SUM(e.delta), 0) AS balance
           FROM accounts a LEFT JOIN ledger_entries e ON e.account_id = a.id
           WHERE a.trip_id = ? GROUP BY a.id""",
        (trip_id,),
    ).fetchall()
    return {row["account_id"]: row["balance"] for row in rows}


def account_names(conn: Any, trip_id: int) -> dict[int, str]:
    rows = conn.execute("SELECT id, name FROM accounts WHERE trip_id = ?", (trip_id,)).fetchall()
    return {row["id"]: row["name"] for row in rows}


# --- Курсы ------------------------------------------------------------------ #
def save_rate(
    conn: Any,
    trip_id: int,
    from_currency: str,
    to_currency: str,
    rate: Decimal,
    source: str,
    *,
    created_at: str | None = None,
) -> None:
    """Записывает курс пары в историю курсов путешествия (1 from = rate to)."""
    if rate <= 0:
        raise WalletError("Курс должен быть положительным числом.")
    if source not in RATE_SOURCES:
        raise ValueError(f"Неизвестный источник курса: {source}")
    conn.execute(
        """INSERT INTO exchange_rates (trip_id, from_currency, to_currency, rate, source, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (trip_id, from_currency, to_currency, rate_text(rate), source, created_at or now_str()),
    )


def set_accounting_rate(conn: Any, trip: Trip, rate: Decimal, source: str) -> None:
    """Меняет учётный курс путешествия и добавляет запись в историю курсов."""
    if rate <= 0:
        raise WalletError("Курс должен быть положительным числом.")
    conn.execute(
        "UPDATE trips SET accounting_rate = ?, updated_at = ? WHERE id = ?",
        (rate_text(rate), now_str(), trip.id),
    )
    save_rate(conn, trip.id, trip.destination_currency, trip.home_currency, rate, source)


def accounting_rate_history(conn: Any, trip: Trip, limit: int = 2) -> list[tuple[Decimal, str]]:
    """Последние значения учётного курса: ``[(курс, время), ...]`` от нового к старому."""
    rows = conn.execute(
        """SELECT rate, created_at FROM exchange_rates
           WHERE trip_id = ? AND from_currency = ? AND to_currency = ?
           ORDER BY created_at DESC, id DESC LIMIT ?""",
        (trip.id, trip.destination_currency, trip.home_currency, limit),
    ).fetchall()
    return [(Decimal(row["rate"]), row["created_at"]) for row in rows]


def latest_saved_rate(conn: Any, trip_id: int, from_currency: str, to_currency: str) -> tuple[Decimal, str] | None:
    """Последний сохранённый курс пары: ``(курс, время записи)`` или ``None``, если курса не было."""
    row = conn.execute(
        """SELECT rate, created_at FROM exchange_rates
           WHERE trip_id = ? AND from_currency = ? AND to_currency = ?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (trip_id, from_currency, to_currency),
    ).fetchone()
    return (Decimal(row["rate"]), row["created_at"]) if row else None


def rate_graph(conn: Any, trip: Trip) -> dict[str, dict[str, Decimal]]:
    """Граф курсов путешествия: для каждой валюты — известные курсы в связанные валюты.

    Рёбра берутся из сохранённых курсов (из API и введённых вручную); учётный
    курс путешествия главнее сохранённых записей той же пары.
    """
    graph: dict[str, dict[str, Decimal]] = {}
    rows = conn.execute(
        "SELECT from_currency, to_currency, rate FROM exchange_rates WHERE trip_id = ? ORDER BY created_at, id",
        (trip.id,),
    ).fetchall()
    for row in rows:
        rate = Decimal(row["rate"])
        if rate <= 0:
            continue
        graph.setdefault(row["from_currency"], {})[row["to_currency"]] = rate
        graph.setdefault(row["to_currency"], {})[row["from_currency"]] = Decimal(1) / rate
    accounting = trip.accounting_rate
    graph.setdefault(trip.destination_currency, {})[trip.home_currency] = accounting
    graph.setdefault(trip.home_currency, {})[trip.destination_currency] = Decimal(1) / accounting
    return graph


def path_rate(graph: Mapping[str, Mapping[str, Decimal]], start: str, target: str) -> Decimal | None:
    """Курс из ``start`` в ``target`` по кратчайшей цепочке рёбер графа."""
    if start == target:
        return Decimal(1)
    reached = {start: Decimal(1)}
    queue: deque[str] = deque([start])
    while queue:
        node = queue.popleft()
        for neighbour, edge in graph.get(node, {}).items():
            if neighbour in reached:
                continue
            reached[neighbour] = reached[node] * edge
            if neighbour == target:
                return reached[neighbour]
            queue.append(neighbour)
    return None


def conversion_rate(conn: Any, trip: Trip, from_currency: str, to_currency: str) -> Decimal | None:
    """Курс для пересчёта суммы между двумя валютами или ``None``, если курс неизвестен."""
    return path_rate(rate_graph(conn, trip), from_currency, to_currency)


# --- Сводка по кошельку ----------------------------------------------------- #
@dataclass(frozen=True)
class AccountView:
    account: Account
    balance: int
    #: Эквивалент в домашней валюте; ``None`` — курс для этой валюты неизвестен.
    home_value: int | None
    #: Эквивалент в валюте назначения; ``None`` — курс неизвестен.
    destination_value: int | None


@dataclass(frozen=True)
class TripSummary:
    trip: Trip
    accounts: tuple[AccountView, ...]
    #: Сумма оценённых остатков в домашней валюте.
    home_total: int
    #: Остатки на счетах в домашней валюте.
    home_on_accounts: int
    #: Сумма оценённых остатков в валюте назначения.
    destination_total: int
    #: Валюты без курса в домашнюю валюту — их остатки не вошли в оценки.
    unvalued: tuple[str, ...]


def _value(balance: int, currency: str, target: str, rate: Decimal | None) -> int | None:
    if rate is None:
        return None
    return balance if currency == target else money.convert_minor(balance, currency, target, rate)


def summarize(conn: Any, trip: Trip) -> TripSummary:
    """Остатки и эквиваленты всех счетов путешествия по сохранённым курсам, без обращения к API."""
    balances = trip_balances(conn, trip.id)
    graph = rate_graph(conn, trip)
    home_rates: dict[str, Decimal | None] = {}
    destination_rates: dict[str, Decimal | None] = {}
    views: list[AccountView] = []
    home_total = 0
    destination_total = 0
    home_on_accounts = 0
    unvalued: list[str] = []
    for account in list_accounts(conn, trip.id):
        currency = account.currency
        if currency not in home_rates:
            home_rates[currency] = path_rate(graph, currency, trip.home_currency)
            destination_rates[currency] = path_rate(graph, currency, trip.destination_currency)
        balance = balances.get(account.id, 0)
        home_value = _value(balance, currency, trip.home_currency, home_rates[currency])
        destination_value = _value(
            balance, currency, trip.destination_currency, destination_rates[currency]
        )
        if home_value is None:
            if balance and currency not in unvalued:
                unvalued.append(currency)
        else:
            home_total += home_value
            if currency == trip.home_currency:
                home_on_accounts += balance
        if destination_value is not None:
            destination_total += destination_value
        views.append(AccountView(account, balance, home_value, destination_value))
    return TripSummary(
        trip, tuple(views), home_total, home_on_accounts, destination_total, tuple(unvalued)
    )


def trip_currencies(conn: Any, trip: Trip) -> list[str]:
    """Валюты, в которых есть счета или операции путешествия — для фильтра истории."""
    rows = conn.execute(
        """SELECT DISTINCT currency FROM (
               SELECT currency FROM accounts WHERE trip_id = ?
               UNION SELECT currency FROM transactions WHERE trip_id = ?
               UNION SELECT source_currency FROM transactions
                   WHERE trip_id = ? AND source_currency IS NOT NULL
               UNION SELECT destination_currency FROM transactions
                   WHERE trip_id = ? AND destination_currency IS NOT NULL
           ) ORDER BY currency""",
        (trip.id, trip.id, trip.id, trip.id),
    ).fetchall()
    return [row["currency"] for row in rows]
