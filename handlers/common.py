"""Общие помощники обработчиков: текущее путешествие, счета и подписи к ним."""

from __future__ import annotations

from dataclasses import dataclass

import currency_service as money
import dialog
import runtime
import wallet_service as ws
from models import ACCOUNT_TYPE_ICONS, Account, Trip


@dataclass(frozen=True)
class Wallet:
    """Снимок текущего путешествия: путешествие, счета и остатки."""

    trip: Trip
    accounts: list[Account]
    balances: dict[int, int]

    def balance(self, account: Account) -> int:
        return self.balances.get(account.id, 0)


def load_wallet(ctx: dialog.Context, trip_id: int | None = None) -> Wallet | None:
    """Текущее (или заданное) путешествие пользователя вместе со счетами и остатками."""
    with runtime.get_db().read() as conn:
        trip = ws.require_trip(conn, ctx.user.id, trip_id) if trip_id else ws.active_trip(conn, ctx.user)
        if trip is None:
            return None
        return Wallet(trip, ws.list_accounts(conn, trip.id), ws.trip_balances(conn, trip.id))


def has_trips(ctx: dialog.Context) -> bool:
    with runtime.get_db().read() as conn:
        return bool(ws.list_trips(conn, ctx.user.id))


def no_trip_screen(ctx: dialog.Context) -> None:
    """Подсказка: сначала нужно выбрать или создать путешествие."""
    from keyboards import start_menu

    lines = ["У вас нет активного путешествия."]
    if has_trips(ctx):
        lines.append("Откройте «Мои путешествия» и выберите одно из существующих.")
    lines.append("Или создайте новое — нажмите кнопку ниже.")
    ctx.show("\n".join(lines), start_menu(has_trips=has_trips(ctx)))


def account_label(account: Account, balance: int | None, suffix: str = "") -> str:
    icon = ACCOUNT_TYPE_ICONS.get(account.account_type, "•")
    text = f"{icon} {account.name}"
    if suffix:
        text += f" · {suffix}"
    elif balance is not None:
        text += f" · {money.format_money(balance, account.currency)}"
    return text

