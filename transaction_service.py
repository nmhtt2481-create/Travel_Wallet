"""Финансовые операции: расходы, пополнения, обмен, переводы, изменение курса и их отмена.

Каждая изменяющая функция получает подключение ``conn`` уже внутри открытой
транзакции (обычно ``BEGIN IMMEDIATE`` — см. :meth:`database.Database.transaction`)
и не открывает и не фиксирует её сама. Проверка остатка и проводка выполняются
в одной транзакции, поэтому обе стороны обмена либо выполняются, либо нет,
а одновременные операции не могут уйти в минус.

Отмена операции — обратные проводки: создаётся запись типа ``reversal`` с
зеркальными суммами, исходная запись остаётся и получает статус ``reversed``.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import currency_service as money
import wallet_service
from database import day_start_utc, now_str
from models import (
    EXCHANGE,
    EXPENSE,
    RATE_CHANGE,
    REVERSAL,
    TOPUP,
    TRANSFER,
    TX_POSTED,
    TX_REVERSED,
    Account,
    Transaction,
    Trip,
)

#: Типы операций, которые можно отменить обратной проводкой.
REVERSIBLE_TYPES = frozenset({EXPENSE, TOPUP, EXCHANGE, TRANSFER, RATE_CHANGE})

HISTORY_PAGE_SIZE = 6


class TransactionError(Exception):
    """Операция не выполнена; текст исключения можно показать пользователю."""


class InsufficientFundsError(TransactionError):
    """На счёте не хватает средств."""

    def __init__(self, account: Account, needed: int, balance: int) -> None:
        self.account = account
        self.needed = needed
        self.balance = balance
        super().__init__(
            f"Недостаточно средств на счёте «{account.name}»: есть "
            f"{money.format_money(balance, account.currency)}, нужно {money.format_money(needed, account.currency)}."
        )


class NotReversibleError(TransactionError):
    """Операцию нельзя отменить."""


class CurrencyMismatchError(TransactionError):
    """Счета в разных валютах — нужна операция обмена с курсом."""


# --- Внутренние помощники --------------------------------------------------- #
def _assert_transaction(conn: Any) -> None:
    if not conn.in_transaction:
        raise RuntimeError("Финансовые операции выполняются только внутри транзакции.")


def _ensure_active(trip: Trip) -> None:
    if not trip.is_active:
        raise TransactionError("Путешествие завершено. Возобновите его, чтобы проводить операции.")


def _require_funds(conn: Any, account: Account, delta: int) -> None:
    """Проверяет, что списание (отрицательный ``delta``) не делает остаток отрицательным."""
    if delta >= 0:
        return
    balance = wallet_service.account_balance(conn, account.id)
    if balance + delta < 0:
        raise InsufficientFundsError(account, -delta, balance)


def _entry(conn: Any, transaction_id: int, account: Account, delta: int, created_at: str) -> None:
    conn.execute(
        "INSERT INTO ledger_entries (transaction_id, account_id, delta, currency, created_at) VALUES (?, ?, ?, ?, ?)",
        (transaction_id, account.id, delta, account.currency, created_at),
    )


_INSERT = """
INSERT INTO transactions (
    user_id, trip_id, transaction_type, amount, currency,
    source_account_id, source_amount, source_currency,
    destination_account_id, destination_amount, destination_currency,
    rate_from_currency, rate_to_currency, exchange_rate, previous_rate,
    home_amount, commission, comment, status, created_at,
    reverses_transaction_id, idempotency_key
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def _optional_rate(rate: Decimal | None) -> str | None:
    return None if rate is None else wallet_service.rate_text(rate)


def _insert(
    conn: Any,
    trip: Trip,
    *,
    tx_type: str,
    amount: int,
    currency: str,
    created_at: str,
    source: Account | None = None,
    source_amount: int | None = None,
    destination: Account | None = None,
    destination_amount: int | None = None,
    rate_from: str | None = None,
    rate_to: str | None = None,
    rate: Decimal | None = None,
    previous_rate: Decimal | None = None,
    home_amount: int | None = None,
    commission: int = 0,
    comment: str | None = None,
    reverses_id: int | None = None,
    idempotency_key: str | None = None,
) -> int:
    cursor = conn.execute(
        _INSERT,
        (
            trip.user_id,
            trip.id,
            tx_type,
            amount,
            currency,
            source.id if source else None,
            source_amount,
            source.currency if source else None,
            destination.id if destination else None,
            destination_amount,
            destination.currency if destination else None,
            rate_from,
            rate_to,
            _optional_rate(rate),
            _optional_rate(previous_rate),
            home_amount,
            commission,
            comment,
            TX_POSTED,
            created_at,
            reverses_id,
            idempotency_key,
        ),
    )
    return cursor.lastrowid


def _by_key(conn: Any, trip: Trip, idempotency_key: str | None) -> Transaction | None:
    """Уже проведённая операция с таким ключом идемпотентности (защита от повтора)."""
    if idempotency_key is None:
        return None
    row = conn.execute(
        "SELECT * FROM transactions WHERE trip_id = ? AND idempotency_key = ?",
        (trip.id, idempotency_key),
    ).fetchone()
    return Transaction.from_row(row) if row else None


def _home_amount(conn: Any, trip: Trip, amount: int, currency: str) -> int | None:
    """Эквивалент суммы в домашней валюте по сохранённым курсам (``None`` — курс неизвестен)."""
    rate = wallet_service.conversion_rate(conn, trip, currency, trip.home_currency)
    if rate is None:
        return None
    return money.convert_minor(amount, currency, trip.home_currency, rate)


def _load(conn: Any, transaction_id: int) -> Transaction:
    row = conn.execute("SELECT * FROM transactions WHERE id = ?", (transaction_id,)).fetchone()
    assert row is not None
    return Transaction.from_row(row)


def get_transaction(conn: Any, trip: Trip, transaction_id: int | None) -> Transaction | None:
    """Операция с проверкой принадлежности пользователю."""
    if transaction_id is None:
        return None
    row = conn.execute(
        "SELECT * FROM transactions WHERE id = ? AND trip_id = ? AND user_id = ?",
        (transaction_id, trip.id, trip.user_id),
    ).fetchone()
    return Transaction.from_row(row) if row else None


def _check_pair(source: Account, destination: Account, amount_minor: int) -> None:
    if source.id == destination.id:
        raise TransactionError("Счета списания и зачисления совпадают.")
    if amount_minor <= 0:
        raise TransactionError("Сумма должна быть больше нуля.")


# --- Проведение операций ---------------------------------------------------- #
def record_expense(
    conn: Any,
    trip: Trip,
    *,
    account: Account,
    amount_minor: int,
    currency: str,
    comment: str | None = None,
    rate: Decimal | None = None,
    idempotency_key: str | None = None,
) -> Transaction:
    """Расход на сумму в валюте ``currency``, оплаченный со счёта ``account``.

    Если валюта счёта отличается, со счёта списывается эквивалент по курсу
    ``rate`` (1 единица ``currency`` = ``rate`` единиц валюты счёта).
    """
    _assert_transaction(conn)
    existing = _by_key(conn, trip, idempotency_key)
    if existing is not None:
        return existing
    _ensure_active(trip)
    if amount_minor <= 0:
        raise TransactionError("Сумма расхода должна быть больше нуля.")
    if account.currency == currency:
        rate, debit = None, amount_minor
    else:
        if rate is None:
            raise TransactionError("Нет курса для пересчёта расхода в валюту счёта.")
        debit = money.convert_minor(amount_minor, currency, account.currency, rate)
        if debit <= 0:
            raise TransactionError(
                "В валюте счёта сумма округляется до нуля. Выберите счёт в другой валюте или увеличьте сумму."
            )
    home_amount = _home_amount(conn, trip, amount_minor, currency)
    _require_funds(conn, account, -debit)
    created_at = now_str()
    transaction_id = _insert(
        conn,
        trip,
        tx_type=EXPENSE,
        amount=amount_minor,
        currency=currency,
        source=account,
        source_amount=debit,
        rate_from=currency if rate is not None else None,
        rate_to=account.currency if rate is not None else None,
        rate=rate,
        home_amount=home_amount,
        comment=comment,
        idempotency_key=idempotency_key,
        created_at=created_at,
    )
    _entry(conn, transaction_id, account, -debit, created_at)
    return _load(conn, transaction_id)


def record_topup(
    conn: Any,
    trip: Trip,
    *,
    account: Account,
    amount_minor: int,
    comment: str | None = None,
    idempotency_key: str | None = None,
) -> Transaction:
    """Пополнение счёта; фиктивного обмена не создаёт."""
    _assert_transaction(conn)
    existing = _by_key(conn, trip, idempotency_key)
    if existing is not None:
        return existing
    _ensure_active(trip)
    if amount_minor <= 0:
        raise TransactionError("Сумма пополнения должна быть больше нуля.")
    created_at = now_str()
    transaction_id = _insert(
        conn,
        trip,
        tx_type=TOPUP,
        amount=amount_minor,
        currency=account.currency,
        destination=account,
        destination_amount=amount_minor,
        home_amount=_home_amount(conn, trip, amount_minor, account.currency),
        comment=comment,
        idempotency_key=idempotency_key,
        created_at=created_at,
    )
    _entry(conn, transaction_id, account, amount_minor, created_at)
    return _load(conn, transaction_id)


def record_exchange(
    conn: Any,
    trip: Trip,
    *,
    source: Account,
    destination: Account,
    amount_minor: int,
    rate: Decimal,
    commission_minor: int = 0,
    comment: str | None = None,
    idempotency_key: str | None = None,
) -> Transaction:
    """Обмен: списание ``amount + комиссия`` с исходного счёта, зачисление ``amount × rate``.

    ``rate`` — сколько единиц валюты зачисления дают за 1 единицу валюты списания;
    комиссия выражается в валюте списания и добавляется сверху к обмениваемой сумме.
    """
    _assert_transaction(conn)
    existing = _by_key(conn, trip, idempotency_key)
    if existing is not None:
        return existing
    _ensure_active(trip)
    _check_pair(source, destination, amount_minor)
    if commission_minor < 0:
        raise TransactionError("Комиссия не может быть отрицательной.")
    credit = money.convert_minor(amount_minor, source.currency, destination.currency, rate)
    if credit <= 0:
        raise TransactionError("Сумма зачисления округляется до нуля — увеличьте сумму обмена.")
    debit = amount_minor + commission_minor
    _require_funds(conn, source, -debit)
    created_at = now_str()
    transaction_id = _insert(
        conn,
        trip,
        tx_type=EXCHANGE,
        amount=amount_minor,
        currency=source.currency,
        source=source,
        source_amount=debit,
        destination=destination,
        destination_amount=credit,
        rate_from=source.currency,
        rate_to=destination.currency,
        rate=rate,
        home_amount=_home_amount(conn, trip, debit, source.currency),
        commission=commission_minor,
        comment=comment,
        idempotency_key=idempotency_key,
        created_at=created_at,
    )
    _entry(conn, transaction_id, source, -debit, created_at)
    _entry(conn, transaction_id, destination, credit, created_at)
    return _load(conn, transaction_id)


def record_transfer(
    conn: Any,
    trip: Trip,
    *,
    source: Account,
    destination: Account,
    amount_minor: int,
    comment: str | None = None,
    idempotency_key: str | None = None,
) -> Transaction:
    """Перевод между счетами в одной валюте: та же сумма списывается и зачисляется."""
    _assert_transaction(conn)
    existing = _by_key(conn, trip, idempotency_key)
    if existing is not None:
        return existing
    _ensure_active(trip)
    _check_pair(source, destination, amount_minor)
    if source.currency != destination.currency:
        raise CurrencyMismatchError("Валюты счетов различаются: нужен обмен с указанием курса.")
    _require_funds(conn, source, -amount_minor)
    created_at = now_str()
    transaction_id = _insert(
        conn,
        trip,
        tx_type=TRANSFER,
        amount=amount_minor,
        currency=source.currency,
        source=source,
        source_amount=amount_minor,
        destination=destination,
        destination_amount=amount_minor,
        home_amount=_home_amount(conn, trip, amount_minor, source.currency),
        comment=comment,
        idempotency_key=idempotency_key,
        created_at=created_at,
    )
    _entry(conn, transaction_id, source, -amount_minor, created_at)
    _entry(conn, transaction_id, destination, amount_minor, created_at)
    return _load(conn, transaction_id)


def change_rate(
    conn: Any,
    trip: Trip,
    new_rate: Decimal,
    *,
    source: str = wallet_service.RATE_MANUAL,
    comment: str | None = None,
) -> Transaction:
    """Изменяет учётный курс; остатки счетов и прошлые операции не пересчитываются."""
    _assert_transaction(conn)
    _ensure_active(trip)
    new_rate = Decimal(new_rate)
    if new_rate <= 0:
        raise TransactionError("Курс должен быть положительным числом.")
    previous = trip.accounting_rate
    wallet_service.set_accounting_rate(conn, trip, new_rate, source)
    transaction_id = _insert(
        conn,
        trip,
        tx_type=RATE_CHANGE,
        amount=0,
        currency=trip.home_currency,
        rate_from=trip.destination_currency,
        rate_to=trip.home_currency,
        rate=new_rate,
        previous_rate=previous,
        comment=comment,
        created_at=now_str(),
    )
    return _load(conn, transaction_id)


def _account_ref(conn: Any, account_id: int | None, currency: str | None) -> Account | None:
    """Счёт операции по данным самой операции — для записи отмены."""
    if account_id is None or currency is None:
        return None
    row = conn.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if row is None:
        raise NotReversibleError("Счёт операции не найден.")
    return Account.from_row(row)


def reverse_transaction(
    conn: Any,
    trip: Trip,
    transaction_id: int,
    *,
    idempotency_key: str | None = None,
) -> Transaction:
    """Отменяет операцию обратными проводками; исходная запись сохраняется."""
    _assert_transaction(conn)
    original = get_transaction(conn, trip, transaction_id)
    if original is None:
        raise NotReversibleError("Операция не найдена.")
    if original.transaction_type == REVERSAL:
        raise NotReversibleError("Отмена операции сама не отменяется.")
    if idempotency_key is not None:
        # Явный ключ идемпотентности — повтор того же запроса: возвращаем уже созданную отмену.
        existing = _by_key(conn, trip, idempotency_key)
        if existing is not None:
            return existing
    if original.status != TX_POSTED:
        raise NotReversibleError("Эта операция уже отменена.")
    _ensure_active(trip)
    key = idempotency_key or f"reversal:{original.id}"

    rows = conn.execute(
        """SELECT e.delta AS entry_delta, a.* FROM ledger_entries e
           JOIN accounts a ON a.id = e.account_id WHERE e.transaction_id = ? ORDER BY e.id""",
        (original.id,),
    ).fetchall()
    mirrored = [(Account.from_row(row), -row["entry_delta"]) for row in rows]
    for account, delta in mirrored:
        _require_funds(conn, account, delta)

    created_at = now_str()
    if original.transaction_type == RATE_CHANGE:
        restored = original.previous_rate
        if restored is None:
            raise NotReversibleError("Не удалось определить прежний курс.")
        wallet_service.set_accounting_rate(conn, trip, restored, wallet_service.RATE_MANUAL)
        transaction_id = _insert(
            conn,
            trip,
            tx_type=REVERSAL,
            amount=0,
            currency=trip.home_currency,
            rate_from=trip.destination_currency,
            rate_to=trip.home_currency,
            rate=restored,
            previous_rate=original.exchange_rate,
            comment=original.comment,
            reverses_id=original.id,
            idempotency_key=key,
            created_at=created_at,
        )
    else:
        transaction_id = _insert(
            conn,
            trip,
            tx_type=REVERSAL,
            amount=original.amount,
            currency=original.currency,
            source=_account_ref(conn, original.source_account_id, original.source_currency),
            source_amount=original.source_amount,
            destination=_account_ref(
                conn, original.destination_account_id, original.destination_currency
            ),
            destination_amount=original.destination_amount,
            rate_from=original.rate_from_currency,
            rate_to=original.rate_to_currency,
            rate=original.exchange_rate,
            home_amount=None if original.home_amount is None else -original.home_amount,
            commission=original.commission,
            comment=original.comment,
            reverses_id=original.id,
            idempotency_key=key,
            created_at=created_at,
        )
    for account, delta in mirrored:
        _entry(conn, transaction_id, account, delta, created_at)
    conn.execute(
        "UPDATE transactions SET status = ?, reversed_transaction_id = ? WHERE id = ?",
        (TX_REVERSED, transaction_id, original.id),
    )
    return _load(conn, transaction_id)


# --- Запросы для истории и отчётов ------------------------------------------ #
def _filters(
    trip: Trip,
    *,
    tx_type: str | None = None,
    account_id: int | None = None,
    currency: str | None = None,
    since: str | None = None,
    until: str | None = None,
) -> tuple[str, list[Any]]:
    """Условия выборки операций с привязкой к пользователю и путешествию."""
    clauses = ["user_id = ?", "trip_id = ?"]
    params: list[Any] = [trip.user_id, trip.id]
    if tx_type:
        clauses.append("transaction_type = ?")
        params.append(tx_type)
    if account_id:
        clauses.append("(source_account_id = ? OR destination_account_id = ?)")
        params.extend([account_id, account_id])
    if currency:
        clauses.append("(currency = ? OR source_currency = ? OR destination_currency = ?)")
        params.extend([currency, currency, currency])
    if since:
        clauses.append("created_at >= ?")
        params.append(since)
    if until:
        clauses.append("created_at <= ?")
        params.append(until)
    return " AND ".join(clauses), params


def list_transactions(
    conn: Any,
    trip: Trip,
    *,
    tx_type: str | None = None,
    account_id: int | None = None,
    currency: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int | None = None,
    offset: int = 0,
) -> list[Transaction]:
    """Операции путешествия по фильтрам, от новых к старым."""
    where, params = _filters(
        trip, tx_type=tx_type, account_id=account_id, currency=currency, since=since, until=until
    )
    sql = f"SELECT * FROM transactions WHERE {where} ORDER BY created_at DESC, id DESC"
    if limit is not None:
        sql += " LIMIT ? OFFSET ?"
        params.extend([limit, offset])
    rows = conn.execute(sql, params).fetchall()
    return [Transaction.from_row(row) for row in rows]


def count_transactions(conn: Any, trip: Trip, **filters: Any) -> int:
    """Число операций по тем же фильтрам — для пагинации."""
    where, params = _filters(trip, **filters)
    row = conn.execute(f"SELECT COUNT(*) AS total FROM transactions WHERE {where}", params).fetchone()
    return row["total"]


def recent_transactions(conn: Any, trip: Trip, limit: int = 3) -> list[Transaction]:
    return list_transactions(conn, trip, limit=limit)


@dataclass(frozen=True)
class ExpenseTotals:
    """Расходы за период по данным самих операций (без пересчёта по новым курсам)."""

    total_home: int
    by_currency: dict[str, int]
    count: int


def expense_totals(conn: Any, trip: Trip, since: str | None = None) -> ExpenseTotals:
    """Расходы путешествия за период; отменённые расходы не считаются."""
    where, params = _filters(trip, tx_type=EXPENSE, since=since)
    rows = conn.execute(
        f"SELECT currency, SUM(amount) AS total FROM transactions "
        f"WHERE {where} AND status = ? GROUP BY currency",
        [*params, TX_POSTED],
    ).fetchall()
    row = conn.execute(
        f"SELECT COALESCE(SUM(home_amount), 0) AS total, COUNT(*) AS count FROM transactions "
        f"WHERE {where} AND status = ?",
        [*params, TX_POSTED],
    ).fetchone()
    return ExpenseTotals(
        total_home=row["total"],
        by_currency={item["currency"]: item["total"] for item in rows},
        count=row["count"],
    )


def ledger_entries(conn: Any, transaction_id: int) -> list[tuple[Account, int]]:
    """Проводки операции: ``[(счёт, изменение остатка), ...]``."""
    rows = conn.execute(
        """SELECT e.delta AS entry_delta, a.* FROM ledger_entries e
           JOIN accounts a ON a.id = e.account_id WHERE e.transaction_id = ? ORDER BY e.id""",
        (transaction_id,),
    ).fetchall()
    return [(Account.from_row(row), row["entry_delta"]) for row in rows]


def day_start_string(utc_offset_minutes: int = 0) -> str:
    """Начало сегодняшнего дня пользователя (в его часовом поясе) строкой времени UTC."""
    return day_start_utc(utc_offset_minutes).strftime("%Y-%m-%d %H:%M:%S.%f")
