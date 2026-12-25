"""Тексты финансовых операций для списков, главного экрана и карточки операции.

Суммы здесь — только отображение фактических сумм операции и её сохранённого
эквивалента в домашней валюте; исторические операции по новым курсам
не пересчитываются.
"""

from __future__ import annotations

from typing import Mapping

import currency_service as money
from database import format_timestamp
from dialog import esc
from models import (
    EXCHANGE,
    EXPENSE,
    RATE_CHANGE,
    REVERSAL,
    TOPUP,
    TRANSFER,
    Account,
    Transaction,
    Trip,
)

MINUS = money.MINUS


def signed(minor: int, currency: str) -> str:
    """``+1 000 CNY`` или ``−100 CNY``."""
    return ("+" if minor > 0 else MINUS) + money.format_money(abs(minor), currency)


def home_hint(tx: Transaction, trip: Trip) -> str:
    """Сохранённый эквивалент в домашней валюте: `` = 1 280 RUB``."""
    if tx.home_amount is None or tx.currency == trip.home_currency:
        return ""
    return f" = {money.format_money(tx.home_amount, trip.home_currency)}"


def reversal_summary(tx: Transaction, entries: list[tuple[Account, int]], trip: Trip) -> str:
    """Отмена операции — какие деньги вернулись на счета (или какой курс восстановлен)."""
    if not entries and tx.rate_from_currency is not None:
        restored, undone = tx.exchange_rate, tx.previous_rate
        if restored is None or undone is None:
            return "Отмена операции"
        return (
            f"Отмена изменения курса: {money.format_rate(undone)} → {money.format_rate(restored)} "
            f"{trip.home_currency} за 1 {trip.destination_currency}"
        )
    parts = [f"{signed(delta, account.currency)} «{account.name}»" for account, delta in entries]
    return "Отмена операции: " + ", ".join(parts)


def rate_text(tx: Transaction) -> str:
    """Курс операции: ``1 RUB = 0,078125 CNY``."""
    if tx.exchange_rate is None or not tx.rate_from_currency or not tx.rate_to_currency:
        return ""
    return f"1 {tx.rate_from_currency} = {money.format_rate(tx.exchange_rate)} {tx.rate_to_currency}"


def short_line(
    tx: Transaction,
    trip: Trip,
    names: Mapping[int, str],
    reversal_entries: list[tuple[Account, int]] | None = None,
    *,
    compact: bool = False,
) -> str:
    """Краткое описание операции: для текста сообщения (с экранированием HTML) или,
    при ``compact=True``, короткая подпись кнопки без экранирования.

    Комментарий и названия счетов вводит пользователь, поэтому в тексте сообщения
    они экранируются — иначе «Цена < 5 & ещё» сломало бы разметку.
    """
    kind = tx.transaction_type
    if kind == EXPENSE:
        text = f"{tx.comment or 'Расход'}: {signed(-tx.amount, tx.currency)}"
    elif kind == TOPUP:
        text = f"Пополнение «{names.get(tx.destination_account_id, 'счёт')}»: {signed(tx.amount, tx.currency)}"
    elif kind == EXCHANGE:
        text = (
            f"Обмен: {signed(-(tx.source_amount or 0), tx.source_currency or tx.currency)} → "
            f"{signed(tx.destination_amount or 0, tx.destination_currency or tx.currency)}"
        )
    elif kind == TRANSFER:
        text = (
            f"Перевод: {signed(-tx.amount, tx.currency)} → "
            f"{signed(tx.destination_amount or 0, tx.destination_currency or tx.currency)}"
        )
    elif kind == REVERSAL:
        text = reversal_summary(tx, reversal_entries or [], trip)
    elif kind == RATE_CHANGE:
        text = (
            f"Курс: {money.format_rate(tx.previous_rate or 0)} → {money.format_rate(tx.exchange_rate or 0)} "
            f"{trip.home_currency} за 1 {trip.destination_currency}"
        )
    else:
        text = tx.type_label
    if not compact:
        if kind == EXPENSE:
            text += home_hint(tx, trip)
        if tx.is_reversed and kind != REVERSAL:
            text += " (отменено)"
        return esc(text)
    return text


def account_name(names: Mapping[int, str], account_id: int | None) -> str:
    return names.get(account_id, "счёт") if account_id is not None else "—"


def full_lines(
    tx: Transaction,
    trip: Trip,
    names: Mapping[int, str],
    entries: list[tuple[Account, int]],
    utc_offset_minutes: int = 0,
) -> list[str]:
    """Подробное описание операции для карточки."""
    kind = tx.transaction_type
    icon = {EXPENSE: "✍️", TOPUP: "➕", EXCHANGE: "🔁", TRANSFER: "↔️", REVERSAL: "↩️", RATE_CHANGE: "📈"}.get(
        kind, "•"
    )
    when = format_timestamp(tx.created_at, utc_offset_minutes)
    lines = [f"{icon} <b>{esc(tx.type_label)}</b> · {when}", ""]
    if kind == REVERSAL:
        lines.append(esc(reversal_summary(tx, entries, trip)))
    elif kind == RATE_CHANGE:
        lines.append(
            f"Курс: {money.format_rate(tx.previous_rate or 0)} → "
            f"<b>{money.format_rate(tx.exchange_rate or 0)}</b> {trip.home_currency} за 1 {trip.destination_currency}"
        )
    else:
        lines.append(f"Сумма: <b>{money.format_money(tx.amount, tx.currency)}</b>{esc(home_hint(tx, trip))}")
        if tx.comment:
            lines.append(f"Комментарий: {esc(tx.comment)}")
        if tx.source_account_id is not None:
            side = "Оплачено со счёта" if kind == EXPENSE else "Списано со счёта"
            amount = tx.source_amount if tx.source_amount != tx.amount or tx.source_currency != tx.currency else None
            detail = f" ({money.format_money(amount, tx.source_currency or tx.currency)})" if amount else ""
            lines.append(f"{side}: «{esc(account_name(names, tx.source_account_id))}»{detail}")
        if tx.destination_account_id is not None:
            lines.append(
                f"Зачислено на счёт: «{esc(account_name(names, tx.destination_account_id))}» "
                f"({money.format_money(tx.destination_amount or 0, tx.destination_currency or tx.currency)})"
            )
        rate = rate_text(tx)
        if rate:
            lines.append(f"Курс: {rate}")
        if tx.commission:
            lines.append(f"Комиссия: {money.format_money(tx.commission, tx.source_currency or tx.currency)}")
        if tx.home_amount is not None and tx.currency != trip.home_currency:
            lines.append(
                f"В домашней валюте на момент операции: {money.format_money(tx.home_amount, trip.home_currency)}"
            )
    if tx.is_reversed and kind != REVERSAL:
        lines.append("Статус: <b>отменено</b>")
    elif kind == REVERSAL and tx.reverses_transaction_id is not None:
        lines.append(f"Отменяет операцию № {tx.reverses_transaction_id}")
    lines.append(f"№ {tx.id}")
    return lines
