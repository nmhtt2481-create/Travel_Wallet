"""Неизменяемые модели записей базы данных и их названия для интерфейса."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Mapping

# --- Счета ------------------------------------------------------------------ #
CASH = "cash"
CARD = "card"
OTHER = "other"
ACCOUNT_TYPES = (CASH, CARD, OTHER)
ACCOUNT_TYPE_LABELS = {CASH: "Наличные", CARD: "Банковская карта", OTHER: "Другое"}
ACCOUNT_TYPE_ICONS = {CASH: "💵", CARD: "💳", OTHER: "📦"}

# --- Путешествия ------------------------------------------------------------ #
TRIP_ACTIVE = "active"
TRIP_COMPLETED = "completed"

# --- Операции --------------------------------------------------------------- #
EXPENSE = "expense"
TOPUP = "topup"
EXCHANGE = "exchange"
TRANSFER = "transfer"
REVERSAL = "reversal"
RATE_CHANGE = "rate_change"
TRANSACTION_TYPES = (EXPENSE, TOPUP, EXCHANGE, TRANSFER, REVERSAL, RATE_CHANGE)
TRANSACTION_TYPE_LABELS = {
    EXPENSE: "Расход",
    TOPUP: "Пополнение",
    EXCHANGE: "Обмен валюты",
    TRANSFER: "Перевод между счетами",
    REVERSAL: "Отмена операции",
    RATE_CHANGE: "Изменение курса",
}

TX_POSTED = "posted"
TX_REVERSED = "reversed"


def _decimal(value: Any) -> Decimal | None:
    return Decimal(value) if value is not None else None


@dataclass(frozen=True)
class User:
    id: int
    telegram_id: int
    username: str | None
    active_trip_id: int | None
    utc_offset_minutes: int
    created_at: str

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "User":
        return cls(
            id=row["id"],
            telegram_id=row["telegram_id"],
            username=row["username"],
            active_trip_id=row["active_trip_id"],
            utc_offset_minutes=row["utc_offset_minutes"],
            created_at=row["created_at"],
        )


@dataclass(frozen=True)
class Trip:
    id: int
    user_id: int
    name: str
    departure_country: str
    destination_country: str
    home_currency: str
    destination_currency: str
    #: Сколько единиц домашней валюты дают за 1 единицу валюты назначения.
    accounting_rate: Decimal
    status: str
    created_at: str
    updated_at: str

    @property
    def is_active(self) -> bool:
        return self.status == TRIP_ACTIVE

    @property
    def has_exchange(self) -> bool:
        """Валюты различаются — нужен учётный курс."""
        return self.home_currency != self.destination_currency

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Trip":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            name=row["name"],
            departure_country=row["departure_country"],
            destination_country=row["destination_country"],
            home_currency=row["home_currency"],
            destination_currency=row["destination_currency"],
            accounting_rate=Decimal(row["accounting_rate"]),
            status=row["status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


@dataclass(frozen=True)
class Account:
    id: int
    trip_id: int
    name: str
    account_type: str
    currency: str
    #: Начальный остаток в минорных единицах.
    initial_balance: int
    created_at: str

    @property
    def type_label(self) -> str:
        return ACCOUNT_TYPE_LABELS.get(self.account_type, self.account_type)

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Account":
        return cls(
            id=row["id"],
            trip_id=row["trip_id"],
            name=row["name"],
            account_type=row["account_type"],
            currency=row["currency"],
            initial_balance=row["initial_balance"],
            created_at=row["created_at"],
        )


@dataclass(frozen=True)
class Transaction:
    """Финансовая операция.

    ``amount``/``currency`` — основная сумма операции (сумма расхода, сумма
    пополнения, сумма списания при обмене или переводе). ``source_*`` и
    ``destination_*`` — фактические суммы списания и зачисления в валютах
    соответствующих счетов. ``exchange_rate`` — курс «1 ``rate_from_currency``
    = ``exchange_rate`` ``rate_to_currency``». ``home_amount`` — эквивалент
    в домашней валюте на момент операции.
    """

    id: int
    user_id: int
    trip_id: int
    transaction_type: str
    amount: int
    currency: str
    source_account_id: int | None
    source_amount: int | None
    source_currency: str | None
    destination_account_id: int | None
    destination_amount: int | None
    destination_currency: str | None
    rate_from_currency: str | None
    rate_to_currency: str | None
    exchange_rate: Decimal | None
    previous_rate: Decimal | None
    home_amount: int | None
    commission: int
    comment: str | None
    status: str
    created_at: str
    reversed_transaction_id: int | None
    reverses_transaction_id: int | None
    idempotency_key: str | None

    @property
    def type_label(self) -> str:
        return TRANSACTION_TYPE_LABELS.get(self.transaction_type, self.transaction_type)

    @property
    def is_reversed(self) -> bool:
        return self.status == TX_REVERSED

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> "Transaction":
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            trip_id=row["trip_id"],
            transaction_type=row["transaction_type"],
            amount=row["amount"],
            currency=row["currency"],
            source_account_id=row["source_account_id"],
            source_amount=row["source_amount"],
            source_currency=row["source_currency"],
            destination_account_id=row["destination_account_id"],
            destination_amount=row["destination_amount"],
            destination_currency=row["destination_currency"],
            rate_from_currency=row["rate_from_currency"],
            rate_to_currency=row["rate_to_currency"],
            exchange_rate=_decimal(row["exchange_rate"]),
            previous_rate=_decimal(row["previous_rate"]),
            home_amount=row["home_amount"],
            commission=row["commission"],
            comment=row["comment"],
            status=row["status"],
            created_at=row["created_at"],
            reversed_transaction_id=row["reversed_transaction_id"],
            reverses_transaction_id=row["reverses_transaction_id"],
            idempotency_key=row["idempotency_key"],
        )
