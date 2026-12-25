"""Тесты путешествий, счетов, остатков и курсов (без проводок — они в test_transactions)."""

from __future__ import annotations

from decimal import Decimal

import pytest

import transaction_service as ts
import wallet_service as ws
from conftest import ALICE
from models import CARD, CASH, OTHER, TRIP_ACTIVE, TRIP_COMPLETED, Account, User

RATE = Decimal("12.8")


def reload_trip(db, user_id, trip_id):
    with db.read() as conn:
        return ws.require_trip(conn, user_id, trip_id)


def current(db, telegram_id):
    with db.read() as conn:
        return ws.get_or_create_user(conn, telegram_id, None)


def make_trip(conn, user, name, currency, rate):
    return ws.create_trip(
        conn, user, name=name, departure_country="Россия", destination_country=name,
        home_currency="RUB", destination_currency=currency, accounting_rate=Decimal(rate), rate_source="manual",
    )


# --- Пользователи ----------------------------------------------------------- #
def test_first_contact_creates_user_once(db):
    with db.transaction() as conn:
        first = ws.get_or_create_user(conn, ALICE, "alice")
        second = ws.get_or_create_user(conn, ALICE, "alice")
    assert first.id == second.id
    assert first.telegram_id == ALICE and first.username == "alice"
    assert first.active_trip_id is None and first.utc_offset_minutes == 0
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1


def test_username_is_updated_when_changed(db, alice):
    with db.transaction() as conn:
        updated = ws.get_or_create_user(conn, ALICE, "new_name")
    assert isinstance(updated, User) and updated.id == alice.id and updated.username == "new_name"


def test_different_users_are_independent(db, alice, bob):
    assert alice.id != bob.id and alice.telegram_id != bob.telegram_id


def test_set_utc_offset(db, alice):
    with db.transaction() as conn:
        assert ws.set_utc_offset(conn, alice, 480).utc_offset_minutes == 480
        with pytest.raises(ws.WalletError):
            ws.set_utc_offset(conn, alice, 9000)
    assert current(db, ALICE).utc_offset_minutes == 480


# --- Создание путешествия --------------------------------------------------- #
def test_create_trip_sets_fields_accounts_rate_history_and_active_pointer(db, alice, accounts):
    trip = reload_trip(db, alice.id, accounts["Карта RUB"].trip_id)
    assert trip.user_id == alice.id
    assert trip.name == "Китай"
    assert trip.departure_country == "Россия" and trip.destination_country == "Китай"
    assert trip.home_currency == "RUB" and trip.destination_currency == "CNY"
    assert trip.status == TRIP_ACTIVE and trip.is_active and trip.has_exchange
    with db.read() as conn:
        rates = conn.execute(
            "SELECT from_currency, to_currency, rate, source FROM exchange_rates"
        ).fetchall()
    assert [(r["from_currency"], r["to_currency"], Decimal(r["rate"]), r["source"]) for r in rates] == [
        ("CNY", "RUB", RATE, ws.RATE_API)
    ]
    assert current(db, ALICE).active_trip_id == trip.id


def test_currency_codes_are_normalised(db, alice):
    with db.transaction() as conn:
        trip = ws.create_trip(
            conn, alice, name="  Поездка  ", departure_country="Россия", destination_country="Китай",
            home_currency="rub", destination_currency="cny", accounting_rate=Decimal(1), rate_source="manual",
        )
        account = ws.create_account(conn, trip.id, name=None, account_type=CASH, currency=" usd ")
        saved = conn.execute("SELECT from_currency, to_currency FROM exchange_rates").fetchone()
    assert trip.home_currency == "RUB" and trip.destination_currency == "CNY" and trip.name == "Поездка"
    assert account.currency == "USD" and account.name == "Наличные USD"
    assert tuple(saved) == ("CNY", "RUB")


def test_create_trip_rejects_bad_input(db, alice):
    base = dict(departure_country="A", destination_country="B", home_currency="RUB",
                destination_currency="CNY", rate_source="api")
    with db.transaction() as conn:
        with pytest.raises(ws.WalletError):
            ws.create_trip(conn, alice, name="   ", accounting_rate=RATE, **base)
        with pytest.raises(ws.WalletError):
            ws.create_trip(conn, alice, name="x", accounting_rate=Decimal(0), **base)
        with pytest.raises(ws.WalletError):
            ws.create_trip(conn, alice, name="x", accounting_rate=RATE,
                           **{**base, "destination_currency": "BTC"})
        with pytest.raises(ValueError):
            ws.create_trip(conn, alice, name="x", accounting_rate=RATE,
                           **{**base, "rate_source": "guess"})
    with db.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 0


def test_trip_with_same_currencies_has_no_exchange(db, alice):
    with db.transaction() as conn:
        trip = make_trip(conn, alice, "Дом", "RUB", "1")
        assert not trip.has_exchange
        assert ws.conversion_rate(conn, trip, "RUB", "RUB") == Decimal(1)


# --- Счета ------------------------------------------------------------------ #
def test_account_names_are_unique_within_trip(db, trip):
    with db.transaction() as conn, pytest.raises(ws.WalletError):
        ws.create_account(conn, trip.id, name="Наличные CNY", account_type=CASH, currency="CNY")


def test_account_name_can_repeat_in_another_trip(db, alice, trip):
    with db.transaction() as conn:
        other = make_trip(conn, alice, "Япония", "JPY", "0.55")
        account = ws.create_account(conn, other.id, name="Наличные CNY", account_type=CASH, currency="JPY")
        assert ws.get_account(conn, alice.id, account.id).trip_id == other.id
        assert ws.get_account(conn, alice.id, account.id).currency == "JPY"


def test_account_validation(db, trip):
    with db.transaction() as conn:
        with pytest.raises(ws.WalletError):
            ws.create_account(conn, trip.id, name="x", account_type="vault", currency="USD")
        with pytest.raises(ws.WalletError):
            ws.create_account(conn, trip.id, name="x", account_type=CASH, currency="XXX")
        with pytest.raises(ws.WalletError):
            ws.create_account(conn, trip.id, name="x", account_type=CASH, currency="USD", initial_balance=-1)
        with pytest.raises(ws.WalletError):
            ws.create_account(conn, trip.id, name="x", account_type=OTHER, currency="USD", initial_balance=1.5)


def test_default_account_names_by_type(db, trip):
    with db.transaction() as conn:
        cash = ws.create_account(conn, trip.id, name=None, account_type=CASH, currency="USD")
        card = ws.create_account(conn, trip.id, name="   ", account_type=CARD, currency="USD")
        other = ws.create_account(conn, trip.id, name=None, account_type=OTHER, currency="USD")
    assert (cash.name, card.name, other.name) == ("Наличные USD", "Карта USD", "Счёт USD")
    assert isinstance(cash, Account) and cash.type_label == "Наличные"
    assert card.type_label == "Банковская карта" and other.type_label == "Другое"


def test_accounts_are_listed_stably(db, trip):
    with db.transaction() as conn:
        ws.create_account(conn, trip.id, name="Карта USD", account_type=CARD, currency="USD")
        names = [account.name for account in ws.list_accounts(conn, trip.id)]
    assert names == ["Наличные CNY", "Карта CNY", "Карта RUB", "Карта USD"]


# --- Владелец: чужие данные недоступны --------------------------------------- #
def test_trips_and_accounts_are_isolated_between_users(db, alice, bob, trip, accounts):
    account = accounts["Наличные CNY"]
    with db.read() as conn:
        assert ws.get_trip(conn, bob.id, trip.id) is None
        assert ws.get_trip(conn, alice.id, trip.id) is not None
        assert ws.get_account(conn, bob.id, account.id) is None
        assert ws.get_account(conn, alice.id, account.id) is not None
        assert ws.list_trips(conn, bob.id) == []
        assert ws.active_trip(conn, bob) is None
    with db.transaction() as conn:
        with pytest.raises(ws.NotFoundError):
            ws.require_trip(conn, bob.id, trip.id)
        with pytest.raises(ws.NotFoundError):
            ws.require_account(conn, bob.id, account.id)
        with pytest.raises(ws.NotFoundError):
            ws.activate_trip(conn, bob, trip.id)


def test_list_trips_puts_active_before_completed(db, alice, trip):
    with db.transaction() as conn:
        second = make_trip(conn, alice, "Германия", "EUR", "108")
        ws.finish_trip(conn, alice, second)
        assert [item.name for item in ws.list_trips(conn, alice.id)] == ["Китай", "Германия"]


# --- Переключение, завершение, возобновление, удаление ------------------------ #
def test_activate_switches_current_trip_and_keeps_accounts_separate(db, alice, trip):
    with db.transaction() as conn:
        second = make_trip(conn, alice, "Турция", "TRY", "2.6")
        assert ws.active_trip(conn, alice).id == second.id
        ws.activate_trip(conn, alice, trip.id)
        assert ws.active_trip(conn, alice).id == trip.id
        ws.activate_trip(conn, alice, second.id)
        assert ws.active_trip(conn, alice).id == second.id
        assert ws.list_accounts(conn, second.id) == []
        assert len(ws.list_accounts(conn, trip.id)) == 3


def test_finish_trip_clears_pointer_only_when_current(db, alice, trip):
    with db.transaction() as conn:
        second = make_trip(conn, alice, "Турция", "TRY", "2.6")
        ws.activate_trip(conn, alice, trip.id)
        ws.finish_trip(conn, alice, second)
        assert ws.active_trip(conn, alice).id == trip.id
        ws.finish_trip(conn, alice, trip)
        assert ws.active_trip(conn, alice) is None
    assert reload_trip(db, alice.id, trip.id).status == TRIP_COMPLETED
    assert reload_trip(db, alice.id, second.id).status == TRIP_COMPLETED


def test_resume_trip_makes_it_current(db, alice, trip):
    with db.transaction() as conn:
        ws.finish_trip(conn, alice, trip)
        with pytest.raises(ws.WalletError):
            ws.activate_trip(conn, alice, trip.id)
        ws.resume_trip(conn, alice, trip)
    trip_now = reload_trip(db, alice.id, trip.id)
    assert trip_now.is_active and current(db, ALICE).active_trip_id == trip.id


def test_rename_trip(db, alice, trip):
    with db.transaction() as conn:
        ws.rename_trip(conn, trip, "  Китай — 2027  ")
        with pytest.raises(ws.WalletError):
            ws.rename_trip(conn, trip, "   ")
    assert reload_trip(db, alice.id, trip.id).name == "Китай — 2027"


def test_delete_trip_removes_everything_and_clears_pointer(db, alice, trip, accounts):
    with db.transaction() as conn:
        ts.record_expense(conn, trip, account=accounts["Наличные CNY"], amount_minor=10000, currency="CNY")
        ws.delete_trip(conn, alice, trip)
    with db.read() as conn:
        for table in ("trips", "accounts", "transactions", "ledger_entries", "exchange_rates"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    assert current(db, ALICE).active_trip_id is None


def test_delete_trip_checks_owner(db, alice, bob, trip, accounts):
    with db.transaction() as conn:
        ws.delete_trip(conn, bob, trip)
    with db.read() as conn:
        assert ws.get_trip(conn, alice.id, trip.id) is not None
        assert len(ws.list_accounts(conn, trip.id)) == 3


# --- Остатки и курсы --------------------------------------------------------- #
def test_balance_equals_initial_plus_entries(db, trip, accounts):
    cash = accounts["Наличные CNY"]
    with db.transaction() as conn:
        ts.record_expense(conn, trip, account=cash, amount_minor=10000, currency="CNY")
        ts.record_topup(conn, trip, account=cash, amount_minor=50000)
        balances = ws.trip_balances(conn, trip.id)
        assert ws.account_balance(conn, cash.id) == 140000
    assert balances[cash.id] == 140000
    assert balances[accounts["Карта RUB"].id] == 4000000


@pytest.mark.parametrize(
    ("src", "dst", "expected"),
    [("CNY", "RUB", RATE), ("RUB", "CNY", Decimal("0.078125")), ("USD", "USD", Decimal(1))],
)
def test_accounting_rate_and_its_inverse(db, trip, src, dst, expected):
    with db.read() as conn:
        assert ws.conversion_rate(conn, trip, src, dst) == expected


def test_unknown_pair_has_no_rate(db, trip):
    with db.read() as conn:
        assert ws.conversion_rate(conn, trip, "EUR", "RUB") is None
        assert ws.conversion_rate(conn, trip, "USD", "CNY") is None


def test_saved_rate_adds_pair_and_chains_through_home_currency(db, trip):
    with db.transaction() as conn:
        ws.save_rate(conn, trip.id, "EUR", "RUB", Decimal("110"), ws.RATE_API)
        assert ws.conversion_rate(conn, trip, "EUR", "RUB") == Decimal(110)
        assert ws.conversion_rate(conn, trip, "RUB", "EUR") == Decimal(1) / Decimal(110)
        # EUR → RUB → CNY и обратно
        assert ws.conversion_rate(conn, trip, "EUR", "CNY") == Decimal(110) / RATE
        assert ws.conversion_rate(conn, trip, "CNY", "EUR") == RATE / Decimal(110)


def test_latest_saved_rate_wins(db, trip):
    with db.transaction() as conn:
        ws.save_rate(conn, trip.id, "USD", "RUB", Decimal("95"), ws.RATE_API)
        ws.save_rate(conn, trip.id, "USD", "RUB", Decimal("96.5"), ws.RATE_API)
        assert ws.conversion_rate(conn, trip, "USD", "RUB") == Decimal("96.5")


def test_accounting_rate_overrides_saved_rows_of_same_pair(db, trip):
    with db.transaction() as conn:
        ws.save_rate(conn, trip.id, "CNY", "RUB", Decimal("999"), ws.RATE_MANUAL)
        assert ws.conversion_rate(conn, trip, "CNY", "RUB") == RATE


def test_set_accounting_rate_updates_trip_and_history(db, alice, trip):
    with db.transaction() as conn:
        ws.set_accounting_rate(conn, trip, Decimal("13.1"), ws.RATE_MANUAL)
        history = ws.accounting_rate_history(conn, trip)
        # курс читается из базы; переданный объект путешествия мог устареть
        assert ws.conversion_rate(conn, ws.require_trip(conn, alice.id, trip.id), "CNY", "RUB") == Decimal("13.1")
    assert [rate for rate, _ in history] == [Decimal("13.1"), RATE]
    assert history[0][1] >= history[1][1]
    assert reload_trip(db, alice.id, trip.id).accounting_rate == Decimal("13.1")


def test_bad_rates_are_rejected(db, trip):
    with db.transaction() as conn:
        with pytest.raises(ws.WalletError):
            ws.save_rate(conn, trip.id, "USD", "RUB", Decimal(0), ws.RATE_API)
        with pytest.raises(ValueError):
            ws.save_rate(conn, trip.id, "USD", "RUB", Decimal(1), "guess")


# --- Сводка по кошельку ------------------------------------------------------ #
def test_summary_matches_spec_example(db, trip):
    """1 000 + 2 906,25 CNY и 40 000 RUB по курсу 12,8 = 90 000 RUB — как в примере ТЗ."""
    with db.read() as conn:
        summary = ws.summarize(conn, trip)
    assert summary.home_total == 9000000
    assert summary.home_on_accounts == 4000000
    assert summary.destination_total == 703125      # 1 000 + 2 906,25 + 3 125 CNY
    assert summary.unvalued == ()
    by_name = {view.account.name: view for view in summary.accounts}
    assert by_name["Наличные CNY"].balance == 100000 and by_name["Наличные CNY"].home_value == 1280000
    assert by_name["Карта CNY"].home_value == 3720000 and by_name["Карта CNY"].destination_value == 290625
    assert by_name["Карта RUB"].home_value == 4000000 and by_name["Карта RUB"].destination_value == 312500


def test_summary_reports_third_currency_until_rate_is_saved(db, trip):
    with db.transaction() as conn:
        usd = ws.create_account(conn, trip.id, name="Наличные USD", account_type=CASH, currency="USD",
                                initial_balance=10000)
        summary = ws.summarize(conn, trip)
        assert summary.unvalued == ("USD",) and summary.home_total == 9000000

        ws.save_rate(conn, trip.id, "USD", "RUB", Decimal("95"), ws.RATE_API)
        summary = ws.summarize(conn, trip)
    assert summary.unvalued == ()
    assert summary.home_total == 9000000 + 950000
    usd_view = next(view for view in summary.accounts if view.account.id == usd.id)
    assert usd_view.home_value == 950000 and usd_view.destination_value == 74219


def test_summary_ignores_empty_unvalued_account(db, trip):
    with db.transaction() as conn:
        ws.create_account(conn, trip.id, name="Наличные EUR", account_type=CASH, currency="EUR")
        assert ws.summarize(conn, trip).unvalued == ()


def test_trip_currencies_collect_accounts_and_operations(db, trip):
    with db.transaction() as conn:
        cash = ws.list_accounts(conn, trip.id)[0]
        ts.record_expense(conn, trip, account=cash, amount_minor=1000, currency="USD", rate=Decimal("1.2"))
        assert ws.trip_currencies(conn, trip) == ["CNY", "RUB", "USD"]


def test_account_names_map(db, trip):
    with db.read() as conn:
        names = ws.account_names(conn, trip.id)
    assert set(names.values()) == {"Наличные CNY", "Карта CNY", "Карта RUB"}
