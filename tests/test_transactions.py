"""Тесты финансовых операций: расходы, пополнения, обмен, переводы, курс и их отмена.

Каждая операция проверяется вместе с остатками счетов: списание и зачисление
либо выполняются оба, либо не выполняется ни одно.
"""

from __future__ import annotations

import threading
from decimal import Decimal

import pytest

import currency_service as money
import transaction_service as ts
import wallet_service as ws
from database import Database, parse_timestamp
from models import EXCHANGE, EXPENSE, RATE_CHANGE, REVERSAL, TOPUP, TRANSFER, TX_POSTED, TX_REVERSED, CASH
from wallet_service import NewAccount

RATE = Decimal("12.8")                 # 1 CNY = 12,8 RUB
CNY_PER_RUB = Decimal(1) / RATE        # 0,078125 CNY за 1 RUB


def balance(db, account_id):
    with db.read() as conn:
        return ws.account_balance(conn, account_id)


def count(db, tx_type=None):
    with db.read() as conn:
        if tx_type is None:
            row = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()
        else:
            row = conn.execute("SELECT COUNT(*) FROM transactions WHERE transaction_type = ?", (tx_type,)).fetchone()
        return row[0]


def reload_trip(db, trip):
    with db.read() as conn:
        return ws.require_trip(conn, trip.user_id, trip.id)


# --- Расходы ---------------------------------------------------------------- #
def test_expense_in_account_currency(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        tx = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY", comment="Обед")
    assert tx.transaction_type == EXPENSE and tx.status == TX_POSTED
    assert tx.amount == 10000 and tx.currency == "CNY" and tx.comment == "Обед"
    assert tx.source_account_id == cash.id and tx.source_amount == 10000
    assert tx.destination_account_id is None and tx.exchange_rate is None
    assert tx.home_amount == 128000                      # 100 CNY × 12,8 = 1 280 RUB
    assert parse_timestamp(tx.created_at).tzinfo is not None   # дата и время операции сохранены
    assert balance(db, cash.id) == 90000
    assert count(db, EXPENSE) == 1


def test_expense_paid_from_home_currency_account(db, trip, accounts):
    """Решение №1: расход в валюте назначения можно оплатить с рублёвого счёта."""
    rub_card = accounts["Карта RUB"]
    with db.transaction() as conn:
        rate = ws.conversion_rate(conn, trip, "CNY", "RUB")
        tx = ts.record_expense(conn, trip, account=rub_card, amount_minor=10000, currency="CNY", rate=rate)
    assert tx.source_amount == 128000 and tx.source_currency == "RUB"
    assert tx.rate_from_currency == "CNY" and tx.rate_to_currency == "RUB" and tx.exchange_rate == RATE
    assert tx.home_amount == 128000
    assert balance(db, rub_card.id) == 4000000 - 128000
    assert balance(db, accounts["Наличные CNY"].id) == 100000


def test_expense_cross_currency_requires_rate(db, trip, accounts):
    with db.transaction() as conn, pytest.raises(ts.TransactionError):
        ts.record_expense(conn, trip, account=accounts["Карта RUB"], amount_minor=10000, currency="CNY")


def test_expense_insufficient_funds_changes_nothing(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn, pytest.raises(ts.InsufficientFundsError) as info:
        ts.record_expense(conn, trip, account=cash, amount_minor=200000, currency="CNY")
    assert "Недостаточно средств" in str(info.value)
    assert money.format_money(100000, "CNY") in str(info.value) and money.format_money(200000, "CNY") in str(info.value)
    assert balance(db, cash.id) == 100000 and count(db) == 0


def test_expense_can_spend_the_whole_balance_but_not_more(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        ts.record_expense(conn, trip, account=cash, amount_minor=100000, currency="CNY")
    assert balance(db, cash.id) == 0
    with db.transaction() as conn, pytest.raises(ts.InsufficientFundsError):
        ts.record_expense(conn, trip, account=cash, amount_minor=1, currency="CNY")
    assert balance(db, cash.id) == 0


@pytest.mark.parametrize("amount", [0, -500])
def test_expense_rejects_non_positive_amount(db, trip, accounts, amount):
    with db.transaction() as conn, pytest.raises(ts.TransactionError):
        ts.record_expense(conn, trip, account=accounts["Наличные CNY"], amount_minor=amount, currency="CNY")


def test_expense_whose_debit_rounds_to_zero_is_refused(db, trip, accounts):
    """Дефект независимой проверки: нулевое списание нарушало ограничение проводки вместо отказа."""
    rub_card = accounts["Карта RUB"]
    with db.transaction() as conn, pytest.raises(ts.TransactionError) as info:
        ts.record_expense(conn, trip, account=rub_card, amount_minor=1, currency="CNY", rate=CNY_PER_RUB / 100)
    assert "округляется до нуля" in str(info.value)
    assert balance(db, rub_card.id) == 4000000 and count(db) == 0


def test_expense_in_third_currency_uses_saved_rate(db, trip, accounts):
    """Решение №2: третья валюта оценивается по последнему сохранённому курсу."""
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        ws.save_rate(conn, trip.id, "USD", "RUB", Decimal("95"), ws.RATE_API)
        rate = ws.conversion_rate(conn, trip, "USD", "CNY")
        assert rate == Decimal(95) / RATE
        tx = ts.record_expense(conn, trip, account=cash, amount_minor=1000, currency="USD", rate=rate)
    assert tx.source_amount == 7422                   # 10 USD → 74,21875 CNY → 74,22 CNY
    assert tx.home_amount == 95000                    # 10 USD = 950 RUB


# --- Пополнения -------------------------------------------------------------- #
def test_topup_increases_balance_without_fake_exchange(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        tx = ts.record_topup(conn, trip, account=cash, amount_minor=50000, comment="Перевод от родителей")
    assert tx.transaction_type == TOPUP and tx.amount == 50000 and tx.currency == "CNY"
    assert tx.destination_account_id == cash.id and tx.destination_amount == 50000
    assert tx.source_account_id is None and tx.exchange_rate is None
    assert tx.home_amount == 640000 and tx.comment == "Перевод от родителей"
    assert balance(db, cash.id) == 150000 and count(db, EXCHANGE) == 0


def test_topup_rejects_non_positive_amount(db, trip, accounts):
    with db.transaction() as conn, pytest.raises(ts.TransactionError):
        ts.record_topup(conn, trip, account=accounts["Наличные CNY"], amount_minor=0)


# --- Обмен ------------------------------------------------------------------- #
def test_exchange_debits_amount_plus_commission_and_credits_rounded(db, trip, accounts):
    rub_card, cash = accounts["Карта RUB"], accounts["Наличные CNY"]
    with db.transaction() as conn:
        tx = ts.record_exchange(conn, trip, source=rub_card, destination=cash, amount_minor=1000000,
                                rate=CNY_PER_RUB, commission_minor=10000)
    assert tx.transaction_type == EXCHANGE
    assert tx.amount == 1000000 and tx.currency == "RUB" and tx.source_amount == 1010000
    assert tx.destination_amount == 78125 and tx.destination_currency == "CNY"
    assert tx.rate_from_currency == "RUB" and tx.rate_to_currency == "CNY" and tx.exchange_rate == CNY_PER_RUB
    assert tx.commission == 10000 and tx.home_amount == 1010000
    assert balance(db, rub_card.id) == 2990000 and balance(db, cash.id) == 178125


def test_exchange_rounds_credit_half_up(db, trip, accounts):
    cash, rub_card = accounts["Наличные CNY"], accounts["Карта RUB"]
    with db.transaction() as conn:
        tx = ts.record_exchange(conn, trip, source=cash, destination=rub_card, amount_minor=10000,
                                rate=Decimal("12.82345"))
        assert tx.destination_amount == 128235       # 1 282,345 → 1 282,35 RUB
        tx = ts.record_exchange(conn, trip, source=cash, destination=rub_card, amount_minor=10000,
                                rate=Decimal("12.82344"))
        assert tx.destination_amount == 128234       # 1 282,344 → 1 282,34 RUB


def test_exchange_is_atomic_when_funds_insufficient(db, trip, accounts):
    rub_card, cash = accounts["Карта RUB"], accounts["Наличные CNY"]
    with db.transaction() as conn:
        ts.record_expense(conn, trip, account=rub_card, amount_minor=3900000, currency="RUB")
    assert balance(db, rub_card.id) == 100000        # осталось 1 000 RUB
    with db.transaction() as conn, pytest.raises(ts.InsufficientFundsError):
        ts.record_exchange(conn, trip, source=rub_card, destination=cash, amount_minor=100000,
                           rate=CNY_PER_RUB, commission_minor=500)
    assert balance(db, rub_card.id) == 100000 and balance(db, cash.id) == 100000
    assert count(db, EXCHANGE) == 0


def test_exchange_validates_input(db, trip, accounts):
    rub_card, cash = accounts["Карта RUB"], accounts["Наличные CNY"]
    with db.transaction() as conn:
        with pytest.raises(ts.TransactionError):
            ts.record_exchange(conn, trip, source=cash, destination=cash, amount_minor=100, rate=Decimal(1))
        with pytest.raises(ts.TransactionError):
            ts.record_exchange(conn, trip, source=rub_card, destination=cash, amount_minor=0, rate=CNY_PER_RUB)
        with pytest.raises(ts.TransactionError):
            ts.record_exchange(conn, trip, source=rub_card, destination=cash, amount_minor=100,
                               rate=CNY_PER_RUB, commission_minor=-1)
        with pytest.raises(ValueError):
            ts.record_exchange(conn, trip, source=rub_card, destination=cash, amount_minor=100, rate=Decimal(0))
    assert count(db) == 0


# --- Переводы ---------------------------------------------------------------- #
def test_transfer_same_currency_moves_the_same_amount(db, trip, accounts):
    cash, card = accounts["Наличные CNY"], accounts["Карта CNY"]
    with db.transaction() as conn:
        tx = ts.record_transfer(conn, trip, source=card, destination=cash, amount_minor=20000)
    assert tx.transaction_type == TRANSFER and tx.exchange_rate is None and tx.commission == 0
    assert tx.source_amount == 20000 and tx.destination_amount == 20000
    assert balance(db, card.id) == 270625 and balance(db, cash.id) == 120000
    assert count(db, EXPENSE) == 0


def test_transfer_between_different_currencies_requires_exchange(db, trip, accounts):
    with db.transaction() as conn, pytest.raises(ts.CurrencyMismatchError):
        ts.record_transfer(conn, trip, source=accounts["Карта RUB"], destination=accounts["Наличные CNY"],
                           amount_minor=10000)


def test_transfer_validates_input(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        with pytest.raises(ts.TransactionError):
            ts.record_transfer(conn, trip, source=cash, destination=cash, amount_minor=100)
        with pytest.raises(ts.InsufficientFundsError):
            ts.record_transfer(conn, trip, source=cash, destination=accounts["Карта CNY"], amount_minor=500000)
    assert count(db) == 0 and balance(db, cash.id) == 100000


# --- Изменение курса --------------------------------------------------------- #
def test_rate_change_keeps_balances_and_old_operations(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY")
        balances_before = ws.trip_balances(conn, trip.id)
        change = ts.change_rate(conn, trip, Decimal("13.1"))
    assert change.transaction_type == RATE_CHANGE and change.amount == 0
    assert change.exchange_rate == Decimal("13.1") and change.previous_rate == RATE
    assert change.rate_from_currency == "CNY" and change.rate_to_currency == "RUB"
    trip_now = reload_trip(db, trip)
    assert trip_now.accounting_rate == Decimal("13.1")
    with db.read() as conn:
        assert ws.trip_balances(conn, trip.id) == balances_before
        summary = ws.summarize(conn, trip_now)
        old = ts.get_transaction(conn, trip_now, expense.id)
        assert old.home_amount == 128000                 # прежний расход не пересчитан
        assert ts.ledger_entries(conn, change.id) == []  # курс не трогает деньги
    # 900 CNY × 13,1 + 2 906,25 CNY × 13,1 + 40 000 RUB = 89 861,88 RUB (эквивалент пересчитан)
    assert summary.home_total == 8986188


def test_rate_change_history_is_kept(db, trip):
    with db.transaction() as conn:
        ts.change_rate(conn, trip, Decimal("13.1"))
        ts.change_rate(conn, trip, Decimal("12.9"), source=ws.RATE_API)
        history = ws.accounting_rate_history(conn, trip, limit=3)
    assert [rate for rate, _ in history] == [Decimal("12.9"), Decimal("13.1"), RATE]


def test_rate_change_rejects_bad_rate(db, trip):
    with db.transaction() as conn, pytest.raises(ts.TransactionError):
        ts.change_rate(conn, trip, Decimal(0))


# --- Отмена операций --------------------------------------------------------- #
def test_reverse_expense_returns_money_and_keeps_original(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY", comment="Обед")
        reversal = ts.reverse_transaction(conn, trip, expense.id)
    assert reversal.transaction_type == REVERSAL and reversal.reverses_transaction_id == expense.id
    assert reversal.home_amount == -128000 and reversal.comment == "Обед"
    assert balance(db, cash.id) == 100000
    with db.read() as conn:
        original = ts.get_transaction(conn, trip, expense.id)
        assert original.status == TX_REVERSED and original.reversed_transaction_id == reversal.id
        assert original.source_amount == 10000          # исходная запись сохранена
        assert ts.ledger_entries(conn, reversal.id) == [(cash, 10000)]
        assert [tx.id for tx in ts.list_transactions(conn, trip)] == [reversal.id, expense.id]


def test_double_reversal_is_rejected(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY")
        ts.reverse_transaction(conn, trip, expense.id)
    with db.transaction() as conn, pytest.raises(ts.NotReversibleError):
        ts.reverse_transaction(conn, trip, expense.id)
    assert balance(db, cash.id) == 100000 and count(db, REVERSAL) == 1


def test_reversal_of_reversal_is_rejected(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY")
        reversal = ts.reverse_transaction(conn, trip, expense.id)
        with pytest.raises(ts.NotReversibleError):
            ts.reverse_transaction(conn, trip, reversal.id)
    assert count(db, REVERSAL) == 1


def test_reverse_topup_requires_funds(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        topup = ts.record_topup(conn, trip, account=cash, amount_minor=50000)
        ts.record_expense(conn, trip, account=cash, amount_minor=140000, currency="CNY")
    assert balance(db, cash.id) == 10000               # 100 CNY — меньше, чем отменяемое пополнение
    with db.transaction() as conn, pytest.raises(ts.InsufficientFundsError):
        ts.reverse_transaction(conn, trip, topup.id)
    assert balance(db, cash.id) == 10000 and count(db, REVERSAL) == 0
    with db.read() as conn:
        assert ts.get_transaction(conn, trip, topup.id).status == TX_POSTED


def test_reverse_exchange_is_atomic(db, trip, accounts):
    rub_card, cash = accounts["Карта RUB"], accounts["Наличные CNY"]
    with db.transaction() as conn:
        exchange = ts.record_exchange(conn, trip, source=rub_card, destination=cash, amount_minor=1000000,
                                      rate=CNY_PER_RUB, commission_minor=10000)
        ts.record_expense(conn, trip, account=cash, amount_minor=150000, currency="CNY")
    assert (balance(db, cash.id), balance(db, rub_card.id)) == (28125, 2990000)
    with db.transaction() as conn, pytest.raises(ts.InsufficientFundsError):
        ts.reverse_transaction(conn, trip, exchange.id)
    assert (balance(db, cash.id), balance(db, rub_card.id)) == (28125, 2990000)
    assert count(db, REVERSAL) == 0
    with db.transaction() as conn:
        ts.record_topup(conn, trip, account=cash, amount_minor=50000)
        reversal = ts.reverse_transaction(conn, trip, exchange.id)
    assert reversal.source_amount == 1010000 and reversal.destination_amount == 78125
    # наличные вернулись к состоянию «до обмена» с учётом расхода и пополнения: 1 000 − 1 500 + 500 = 0
    assert (balance(db, cash.id), balance(db, rub_card.id)) == (0, 4000000)
    assert reversal.home_amount == -1010000


def test_reverse_transfer_moves_money_back(db, trip, accounts):
    cash, card = accounts["Наличные CNY"], accounts["Карта CNY"]
    with db.transaction() as conn:
        transfer = ts.record_transfer(conn, trip, source=card, destination=cash, amount_minor=20000)
        ts.reverse_transaction(conn, trip, transfer.id)
    assert balance(db, cash.id) == 100000 and balance(db, card.id) == 290625


def test_reverse_cross_currency_expense_restores_home_amount(db, trip, accounts):
    rub_card = accounts["Карта RUB"]
    with db.transaction() as conn:
        rate = ws.conversion_rate(conn, trip, "CNY", "RUB")
        expense = ts.record_expense(conn, trip, account=rub_card, amount_minor=10000, currency="CNY", rate=rate)
        reversal = ts.reverse_transaction(conn, trip, expense.id)
    assert reversal.source_amount == 128000 and balance(db, rub_card.id) == 4000000


def test_reverse_rate_change_restores_previous_rate(db, trip):
    with db.transaction() as conn:
        change = ts.change_rate(conn, trip, Decimal("13.1"))
        reversal = ts.reverse_transaction(conn, trip, change.id)
    assert reversal.exchange_rate == RATE and reversal.previous_rate == Decimal("13.1")
    assert reload_trip(db, trip).accounting_rate == RATE
    with db.read() as conn:
        history = ws.accounting_rate_history(conn, trip, limit=3)
        assert [rate for rate, _ in history] == [RATE, Decimal("13.1"), RATE]
        assert ts.get_transaction(conn, trip, change.id).status == TX_REVERSED


def test_reversed_expenses_are_excluded_from_totals(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        kept = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY")
        mistake = ts.record_expense(conn, trip, account=cash, amount_minor=5000, currency="CNY")
        ts.reverse_transaction(conn, trip, mistake.id)
        totals = ts.expense_totals(conn, trip)
        assert kept.status == TX_POSTED
    assert totals.count == 1 and totals.by_currency == {"CNY": 10000} and totals.total_home == 128000


def test_reversal_checks_owner(db, alice, bob, trip, accounts):
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=accounts["Наличные CNY"], amount_minor=10000, currency="CNY")
        bob_trip = ws.create_trip(
            conn, bob, name="Китай", departure_country="Россия", destination_country="Китай",
            home_currency="RUB", destination_currency="CNY", accounting_rate=RATE, rate_source="manual",
        )
        assert ts.get_transaction(conn, bob_trip, expense.id) is None
        assert ts.list_transactions(conn, bob_trip) == []
        with pytest.raises(ts.NotReversibleError):
            ts.reverse_transaction(conn, bob_trip, expense.id)
    with db.read() as conn:
        assert ts.get_transaction(conn, trip, expense.id).status == TX_POSTED


def test_reversing_unknown_operation_is_rejected(db, trip):
    with db.transaction() as conn, pytest.raises(ts.NotReversibleError):
        ts.reverse_transaction(conn, trip, 99999)


# --- Идемпотентность --------------------------------------------------------- #
def test_idempotency_key_prevents_double_posting(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        first = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY",
                                  idempotency_key="expense:abc")
        again = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY",
                                  idempotency_key="expense:abc")
    assert again.id == first.id
    assert balance(db, cash.id) == 90000 and count(db) == 1


def test_reversal_is_idempotent_by_default_key(db, trip, accounts):
    """Повторная отмена той же операции в рамках одной транзакции не создаёт вторую проводку."""
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY")
        first = ts.reverse_transaction(conn, trip, expense.id)
        again = ts.reverse_transaction(conn, trip, expense.id, idempotency_key=f"reversal:{expense.id}")
    assert again.id == first.id and balance(db, cash.id) == 100000 and count(db, REVERSAL) == 1


# --- Завершённое путешествие ------------------------------------------------- #
def test_operations_are_rejected_for_completed_trip(db, alice, trip, accounts):
    cash, card, rub = accounts["Наличные CNY"], accounts["Карта CNY"], accounts["Карта RUB"]
    with db.transaction() as conn:
        expense = ts.record_expense(conn, trip, account=cash, amount_minor=1000, currency="CNY")
        ws.finish_trip(conn, alice, trip)
        done = ws.require_trip(conn, alice.id, trip.id)
        for operation in (
            lambda: ts.record_expense(conn, done, account=cash, amount_minor=1000, currency="CNY"),
            lambda: ts.record_topup(conn, done, account=cash, amount_minor=1000),
            lambda: ts.record_exchange(conn, done, source=rub, destination=cash, amount_minor=1000, rate=CNY_PER_RUB),
            lambda: ts.record_transfer(conn, done, source=card, destination=cash, amount_minor=1000),
            lambda: ts.change_rate(conn, done, Decimal("13")),
            lambda: ts.reverse_transaction(conn, done, expense.id),
        ):
            with pytest.raises(ts.TransactionError):
                operation()
    assert balance(db, cash.id) == 99000 and count(db) == 1


# --- История: фильтры и пагинация -------------------------------------------- #
def test_history_filters_and_pagination(db, trip, accounts, monkeypatch):
    cash, card, rub = accounts["Наличные CNY"], accounts["Карта CNY"], accounts["Карта RUB"]
    stamps = iter(["2026-12-24 09:00:00.000000", "2026-12-25 10:00:00.000000", "2026-12-25 11:00:00.000000",
                   "2026-12-26 12:00:00.000000", "2026-12-26 13:00:00.000000"])
    monkeypatch.setattr(ts, "now_str", lambda: next(stamps))
    with db.transaction() as conn:
        a = ts.record_expense(conn, trip, account=cash, amount_minor=1000, currency="CNY", comment="a")
        b = ts.record_expense(conn, trip, account=rub, amount_minor=50000, currency="RUB", comment="b")
        c = ts.record_topup(conn, trip, account=cash, amount_minor=50000)
        d = ts.record_expense(conn, trip, account=cash, amount_minor=2000, currency="CNY", comment="d")
        e = ts.record_transfer(conn, trip, source=card, destination=cash, amount_minor=30000)

        ids = lambda **filters: [tx.id for tx in ts.list_transactions(conn, trip, **filters)]  # noqa: E731
        assert ids() == [e.id, d.id, c.id, b.id, a.id]
        assert ids(tx_type=EXPENSE) == [d.id, b.id, a.id]
        assert ids(tx_type=TRANSFER) == [e.id]
        assert ids(account_id=cash.id) == [e.id, d.id, c.id, a.id]
        assert ids(account_id=card.id) == [e.id]
        assert ids(currency="RUB") == [b.id]
        assert ids(currency="CNY") == [e.id, d.id, c.id, a.id]
        day = dict(since="2026-12-25 00:00:00.000000", until="2026-12-25 23:59:59.999999")
        assert ids(**day) == [c.id, b.id]
        assert ids(tx_type=EXPENSE, **day) == [b.id]
        assert ids(account_id=cash.id, tx_type=EXPENSE) == [d.id, a.id]
        assert [tx.id for tx in ts.list_transactions(conn, trip, limit=2, offset=0)] == [e.id, d.id]
        assert [tx.id for tx in ts.list_transactions(conn, trip, limit=2, offset=2)] == [c.id, b.id]
        assert [tx.id for tx in ts.list_transactions(conn, trip, limit=2, offset=4)] == [a.id]
        assert ts.list_transactions(conn, trip, limit=2, offset=6) == []
        assert ts.count_transactions(conn, trip) == 5
        assert ts.count_transactions(conn, trip, tx_type=EXPENSE) == 3
        assert ts.count_transactions(conn, trip, account_id=card.id, tx_type=TRANSFER) == 1
        assert [tx.id for tx in ts.recent_transactions(conn, trip, 2)] == [e.id, d.id]
        totals = ts.expense_totals(conn, trip, since="2026-12-26 00:00:00.000000")
    assert totals.count == 1 and totals.by_currency == {"CNY": 2000} and totals.total_home == 25600


def test_history_is_scoped_to_trip_and_user(db, alice, bob, trip, accounts):
    with db.transaction() as conn:
        ts.record_expense(conn, trip, account=accounts["Наличные CNY"], amount_minor=1000, currency="CNY")
        other = ws.create_trip(
            conn, alice, name="Германия", departure_country="Россия", destination_country="Германия",
            home_currency="RUB", destination_currency="EUR", accounting_rate=Decimal("108"), rate_source="manual",
        )
        bob_trip = ws.create_trip(
            conn, bob, name="Китай", departure_country="Россия", destination_country="Китай",
            home_currency="RUB", destination_currency="CNY", accounting_rate=RATE, rate_source="manual",
        )
        assert ts.list_transactions(conn, other) == [] and ts.list_transactions(conn, bob_trip) == []
        assert ts.count_transactions(conn, trip) == 1


# --- Одновременные операции -------------------------------------------------- #
def test_parallel_expenses_never_overdraw(tmp_path):
    """Четыре потока списывают по 1 CNY с одного счёта: уйти в минус невозможно."""
    database = Database(tmp_path / "parallel.db")
    database.initialize()
    with database.transaction() as conn:
        user = ws.get_or_create_user(conn, 1, "alice")
        trip = ws.create_trip(
            conn, user, name="Китай", departure_country="Россия", destination_country="Китай",
            home_currency="RUB", destination_currency="CNY", accounting_rate=RATE, rate_source="manual",
            accounts=[NewAccount("Наличные CNY", CASH, "CNY", 10000)],      # ровно 100,00 CNY
        )
        account = ws.list_accounts(conn, trip.id)[0]
        ids = (user.id, trip.id, account.id)

    def worker() -> None:
        try:
            for _ in range(40):
                try:
                    with database.transaction() as conn:
                        current_trip = ws.require_trip(conn, ids[0], ids[1])
                        current_account = ws.get_account(conn, ids[0], ids[2])
                        ts.record_expense(conn, current_trip, account=current_account, amount_minor=100,
                                          currency="CNY")
                except ts.InsufficientFundsError:
                    pass
        finally:
            database.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)
    with database.read() as conn:
        assert ws.account_balance(conn, ids[2]) == 0
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 100
        assert conn.execute("SELECT COALESCE(SUM(delta), 0) FROM ledger_entries").fetchone()[0] == -10000
        assert conn.execute("SELECT MIN(initial_balance + 0) FROM accounts").fetchone()[0] == 10000
    database.close()
