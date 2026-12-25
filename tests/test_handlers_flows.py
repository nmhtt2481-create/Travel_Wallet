"""Обработчики: создание путешествия, расходы, пополнение, обмен, перевод и изменение курса.

Номера сценариев в названиях тестов соответствуют пункту 19 ТЗ. Telegram
заменён записывающей заглушкой, сервис курсов — подставным клиентом: сеть
не используется, реальные деньги не списываются.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import runtime
import wallet_service as ws
from harness import ALICE, accounts_of, balance_of, count_tx, seed_trip
from models import CARD, CASH, EXCHANGE, EXPENSE, RATE_CHANGE, TOPUP, TRANSFER


@pytest.fixture
def trip(app):
    return seed_trip()


def current_trip(telegram_id: int = ALICE):
    with runtime.get_db().read() as conn:
        return ws.active_trip(conn, ws.get_or_create_user(conn, telegram_id, None))


def table_count(table: str) -> int:
    with runtime.get_db().read() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def start_creation(s, *, departure="Россия", destination="Китай"):
    """Ведёт диалог до экрана валют и возвращает его."""
    s.command("newtrip")
    s.tap_data("tr:skip")
    s.send(departure)
    return s.send(destination)


def reach_rate_screen(s, *, initial="100 000"):
    start_creation(s)
    s.tap_data("tr:currencies_ok")
    return s.send(initial)


# --- Сценарии 2–8: создание путешествия ---------------------------------------- #
def test_scenarios_2_to_8_trip_creation_with_api_rate_and_money_split(app):
    s = app.session()
    s.command("newtrip")
    assert "Новое путешествие" in s.text()
    s.send("Китай — 2027")
    assert "Страна отправления" in s.text()
    out = s.send("Россия")
    assert "Страна назначения" in out["text"]

    out = s.send("CN")                                   # код страны тоже распознаётся
    # сценарий 3: валюты определены по странам через current_api
    assert "Домашняя валюта: RUB — Российский рубль" in out["text"]
    assert "Валюта назначения: CNY — Китайский юань" in out["text"]

    s.tap_data("tr:currencies_ok")
    assert "Начальная сумма" in s.text()
    out = s.send("100 000")
    # сценарий 4: курс и результат конвертации из API — ровно один запрос
    assert app.api.calls == [(Decimal("100000"), "RUB", "CNY")]
    assert "1 CNY = 12,8 RUB" in out["text"]
    assert "100 000 RUB = 7 812,5 CNY" in out["text"]

    out = s.tap_data("tr:rate_ok")                       # сценарий 6: распределение средств
    assert "какую часть обменять на CNY" in out["text"]
    out = s.send("60 000")
    assert "4 687,5 CNY: сколько из них наличными" in out["text"]
    s.send("1 000")
    assert "40 000 RUB: сколько из них наличными" in s.text()

    out = s.tap_data("tr:cash_card:h")
    assert "Проверьте путешествие" in out["text"]
    for fragment in ("Название: Китай — 2027", "Курс: 1 CNY = 12,8 RUB (сервис курсов)",
                     "Наличные CNY: 1 000 CNY", "Карта CNY: 3 687,5 CNY", "Карта RUB: 40 000 RUB"):
        assert fragment in out["text"], out["text"]

    assert table_count("trips") == 0                     # до подтверждения ничего не создано
    out = s.tap_data("tr:create")
    assert "Мой кошелёк — Китай — 2027" in out["text"]
    assert "Всего в RUB: <b>100 000 RUB</b>" in out["text"]

    trip = current_trip()
    assert trip.name == "Китай — 2027" and trip.accounting_rate == Decimal("12.8")
    accounts = accounts_of(trip.id)
    # сценарии 7 и 8: наличный счёт и банковская карта созданы
    assert {name: (a.account_type, a.currency, balance_of(a.id)) for name, a in accounts.items()} == {
        "Наличные CNY": (CASH, "CNY", 100000),
        "Карта CNY": (CARD, "CNY", 368750),
        "Карта RUB": (CARD, "RUB", 4000000),
    }
    with runtime.get_db().read() as conn:
        saved = conn.execute("SELECT from_currency, to_currency, rate, source FROM exchange_rates").fetchall()
    assert [(r["from_currency"], r["to_currency"], Decimal(r["rate"]), r["source"]) for r in saved] == [
        ("CNY", "RUB", Decimal("12.8"), "api")
    ]


def test_trip_creation_rejects_bad_input_at_every_step(app):
    s = app.session()
    s.command("newtrip")
    out = s.send("Китай")
    out = s.send("Атлантида")                            # неизвестная страна отправления
    assert "Страна отправления" in out["text"] and "Не узнал страну" in out["text"]
    out = s.send("Россия")
    out = s.send("Атлантида")                            # неизвестная страна назначения
    assert "Страна назначения" in out["text"] and "Не узнал страну" in out["text"]
    s.send("Китай")
    s.tap_data("tr:currencies_ok")
    for bad in ("0", "-100", "abc", "12.505"):
        out = s.send(bad)
        assert "Начальная сумма" in out["text"] and "⚠️" in out["text"], bad
    assert table_count("trips") == 0 and app.api.calls == []


def test_scenario_5_trip_creation_with_manual_rate(app):
    s = app.session()
    out = reach_rate_screen(s)
    out = s.tap_data("tr:rate_manual")
    assert "Введите курс: 1 CNY = ? RUB" in out["text"]
    out = s.send("0")
    assert "больше нуля" in out["text"]
    s.send("12,5")                                       # свой курс — сразу к распределению
    out = s.tap_data("tr:exchange_all")
    assert "8 000 CNY: сколько из них наличными" in out["text"]     # 100 000 / 12,5
    s.tap_data("tr:cash_all:d")
    assert "1 CNY = 12,5 RUB (введён вручную)" in s.text()
    s.tap_data("tr:create")
    trip = current_trip()
    assert trip.accounting_rate == Decimal("12.5")
    assert balance_of(accounts_of(trip.id)["Наличные CNY"].id) == 800000
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT source FROM exchange_rates").fetchone()[0] == "manual"


def test_trip_with_same_currencies_needs_no_rate_and_no_api(app):
    s = app.session()
    out = start_creation(s, departure="Германия", destination="Франция")
    assert "Домашняя валюта: EUR — Евро" in out["text"]
    s.tap_data("tr:currencies_ok")
    out = s.send("500")
    assert "500 EUR: сколько из них наличными" in out["text"]
    assert app.api.calls == []                            # курс не нужен — запросов нет
    s.tap_data("tr:cash_all:d")
    out = s.tap_data("tr:create")
    trip = current_trip()
    assert not trip.has_exchange and trip.accounting_rate == Decimal(1)
    assert "1 EUR = " not in out["text"]                  # строка курса не показывается
    assert set(accounts_of(trip.id)) == {"Наличные EUR"}


def test_scenario_3_country_with_several_currencies_requires_choice(app):
    s = app.session()
    out = start_creation(s, destination="Панама")
    assert "Валюта назначения: выберите: PAB, USD" in out["text"]
    out = s.tap_data("tr:currencies_ok")                  # без валюты дальше не пускает
    assert "введите код валюты" in out["text"].lower()
    out = s.tap_data("tr:pick:dest:USD")
    assert "Валюта назначения: USD — Доллар США" in out["text"]
    out = s.tap_data("tr:edit:home")
    assert "Домашняя валюта" in out["text"]
    out = s.send("EUR")
    assert "Домашняя валюта: EUR — Евро" in out["text"]
    s.tap_data("tr:currencies_ok")
    assert "Начальная сумма" in s.text()


def test_split_variants_all_and_nothing(app):
    s = app.session()
    reach_rate_screen(s)
    s.tap_data("tr:rate_ok")
    s.tap_data("tr:exchange_all")                        # всё в наличные страны назначения
    out = s.tap_data("tr:cash_all:d")
    assert "Наличные CNY: 7 812,5 CNY" in out["text"] and "Карта" not in out["text"]
    s.tap_data("tr:create")
    assert set(accounts_of(current_trip().id)) == {"Наличные CNY"}

    s = app.session()
    reach_rate_screen(s)
    s.tap_data("tr:rate_ok")
    out = s.tap_data("tr:exchange_none")                 # ничего не обменяли — только рублёвая карта
    assert "100 000 RUB: сколько из них наличными" in out["text"]
    s.tap_data("tr:cash_card:h")
    assert "Карта RUB: 100 000 RUB" in s.text()
    s.tap_data("tr:create")
    assert set(accounts_of(current_trip().id)) == {"Карта RUB"}     # второе путешествие стало текущим


def test_cancel_creation_leaves_no_trace(app):
    s = app.session()
    reach_rate_screen(s)
    out = s.tap_data("dlg:cancel")
    assert table_count("trips") == 0
    assert "Создать путешествие" in "".join(text for text, _ in out["buttons"])
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_states").fetchone()[0] == 0


# --- Сценарии 9, 10, 26: расходы ------------------------------------------------ #
def test_scenario_9_and_26_expense_from_cash_shows_conversion(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    out = s.send("100")
    assert "Сумма: <b>100 CNY</b> = 1 280 RUB" in out["text"]          # сценарий 26: точный пересчёт
    assert "Чем оплатили?" in out["text"]
    out = s.tap_text("Наличные CNY")
    assert "Учесть расход 100 CNY" in out["text"] and "Со счёта «Наличные CNY»" in out["text"]
    out = s.tap_data("exp:ok")
    assert "Расход учтён" in out["text"] and "остаток: 900 CNY" in out["text"]
    assert balance_of(accounts["Наличные CNY"].id) == 90000
    assert count_tx(tx_type=EXPENSE) == 1


def test_scenario_10_expense_from_bank_card(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.send("12,50")
    s.tap_text("Карта CNY")
    out = s.tap_data("exp:ok")
    assert "−12,5 CNY = −160 RUB" in out["text"]
    assert balance_of(accounts["Карта CNY"].id) == 290625 - 1250


def test_scenario_11_expense_declined_changes_nothing(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.send("100")
    s.tap_text("Наличные CNY")
    out = s.tap_data("exp:cancel")
    assert "Расход не учтён" in out["text"]
    assert count_tx() == 0 and balance_of(accounts["Наличные CNY"].id) == 100000
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_states").fetchone()[0] == 0


def test_expense_comment_from_message_and_from_button(app, trip):
    s = app.session()
    s.send("100 Обед")
    assert "Комментарий: Обед" in s.text()
    s.tap_text("Наличные CNY")
    assert "Учесть расход 100 CNY (Обед)" in s.text()
    s.tap_data("exp:ok")
    s.send("30")
    s.tap_data("exp:comment")
    s.send("Такси")
    out = s.tap_text("Наличные CNY")
    assert "(Такси)" in out["text"]
    s.tap_data("exp:ok")
    with runtime.get_db().read() as conn:
        comments = sorted(r["comment"] for r in conn.execute("SELECT comment FROM transactions").fetchall())
    assert comments == ["Обед", "Такси"]


def test_expense_in_other_currency_written_in_message(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    out = s.send("100 usd Обед")
    assert "Нет счёта, которым можно оплатить" in out["text"]       # для USD ещё нет курса
    out = s.tap_data("exp:rate")                          # решение №2: один запрос курса к домашней валюте
    assert app.api.calls[-1] == (Decimal(1000), "USD", "RUB")
    assert "Сумма: <b>100 USD</b> = 9 500 RUB" in out["text"]
    out = s.tap_text("Наличные CNY")                      # CNY-счёт оплачивает по цепочке курсов
    assert "Спишется 742,19 CNY" in out["text"]           # 100 USD × 95 / 12,8
    s.tap_data("exp:ok")
    assert balance_of(accounts["Наличные CNY"].id) == 100000 - 74219
    with runtime.get_db().read() as conn:
        row = conn.execute("SELECT currency, source_amount, home_amount FROM transactions").fetchone()
    assert (row["currency"], row["source_amount"], row["home_amount"]) == ("USD", 74219, 950000)


def test_expense_currency_can_be_changed_with_button(app, trip):
    s = app.session()
    s.send("100")
    out = s.tap_data("exp:currency")
    assert "код валюты" in out["text"]
    out = s.send("zzz")
    assert "⚠️" in out["text"]
    out = s.send("usd")
    assert "Сумма: <b>100 USD</b>" in out["text"]
    out = s.tap_data("exp:rate")
    assert "Сумма: <b>100 USD</b> = 9 500 RUB" in out["text"]
    assert s.find_data("dlg:cancel") is not None


def test_scenario_decision_1_expense_paid_from_home_currency_card(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.send("100")
    out = s.tap_text("Карта RUB")
    assert "Спишется 1 280 RUB (на счёте 40 000 RUB)" in out["text"]
    s.tap_data("exp:ok")
    assert balance_of(accounts["Карта RUB"].id) == 4000000 - 128000
    with runtime.get_db().read() as conn:
        row = conn.execute(
            "SELECT currency, source_amount, rate_from_currency, rate_to_currency, exchange_rate FROM transactions"
        ).fetchone()
    assert (row["currency"], row["source_amount"]) == ("CNY", 128000)
    assert (row["rate_from_currency"], row["rate_to_currency"], Decimal(row["exchange_rate"])) == (
        "CNY", "RUB", Decimal("12.8")
    )


def test_expenses_screen_totals(app, trip):
    s = app.session()
    s.send("100 Обед")
    s.tap_text("Наличные CNY")
    s.tap_data("exp:ok")
    out = s.tap_data("menu:expenses")
    assert "Расходы — Китай" in out["text"]
    assert "Сегодня: 100 CNY = 1 280 RUB" in out["text"]
    assert "За поездку: 100 CNY = 1 280 RUB · 1 шт." in out["text"]
    assert "Обед: −100 CNY" in out["text"]
    assert s.find_data("hist:page") is not None


# --- Сценарий 12: пополнение ------------------------------------------------------ #
def test_scenario_12_topup_increases_balance_and_adds_comment(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    out = s.command("topup")
    assert "На какой счёт зачислить деньги?" in out["text"]
    s.tap_text("Наличные CNY")
    out = s.send("abc")
    assert "Не понял сумму" in out["text"]
    s.send("500")
    out = s.tap_data("top:comment")
    s.send("Перевод от родственников")
    out = s.tap_data("top:ok")
    assert "Счёт пополнен" in out["text"] and "+500 CNY на «Наличные CNY»" in out["text"]
    assert "Остаток: 1 500 CNY" in out["text"]
    assert balance_of(accounts["Наличные CNY"].id) == 150000
    assert count_tx(tx_type=TOPUP) == 1 and count_tx(tx_type=EXCHANGE) == 0     # фиктивного обмена нет


def test_topup_creates_new_cash_and_card_accounts(app, trip):
    s = app.session()
    s.command("topup")
    s.tap_data("top:new")
    assert "Выберите валюту счёта" in s.text()
    s.tap_text("Другая валюта")
    s.send("usd")
    assert "Новый счёт в USD" in s.text()
    s.tap_text("Наличные")
    out = s.tap_data("acct:name_skip")
    assert "Пополнение «Наличные USD»" in out["text"]
    out = s.send("50")
    assert "Сумма: <b>50 USD</b>" in out["text"]          # без сохранённого курса эквивалент не показывается
    s.tap_data("top:ok")
    accounts = accounts_of(trip.id)
    assert accounts["Наличные USD"].account_type == CASH and balance_of(accounts["Наличные USD"].id) == 5000

    s.command("topup")
    s.tap_data("top:new")
    s.tap_data("acct:cur:RUB")
    s.tap_text("Банковская карта")
    s.send("Запасная карта")
    assert "Пополнение «Запасная карта»" in s.text()
    s.send("0")                                          # сумма должна быть больше нуля
    assert "больше нуля" in s.text()
    s.send("1 000")
    s.tap_data("top:ok")
    accounts = accounts_of(trip.id)
    assert accounts["Запасная карта"].account_type == CARD
    assert (accounts["Запасная карта"].currency, balance_of(accounts["Запасная карта"].id)) == ("RUB", 100000)


# --- Сценарий 13: обмен ----------------------------------------------------------- #
def test_scenario_13_exchange_with_api_rate_and_commission(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("start")
    out = s.tap_data("menu:exchange")
    assert "С какого счёта списать" in out["text"]
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    out = s.send("10 000")
    assert app.api.calls[-1] == (Decimal("10000.00"), "RUB", "CNY")
    assert "1 RUB = 0,078125 CNY (из сервиса курсов)" in out["text"]
    assert "Зачисление: +781,25 CNY на «Наличные CNY»" in out["text"]
    s.tap_data("x:fee")
    out = s.send("100")
    assert "Комиссия: 100 RUB" in out["text"]
    out = s.tap_data("x:ok")
    assert "Обмен выполнен" in out["text"] and "−10 100 RUB «Карта RUB» → +781,25 CNY «Наличные CNY»" in out["text"]
    assert (balance_of(accounts["Карта RUB"].id), balance_of(accounts["Наличные CNY"].id)) == (2990000, 178125)
    with runtime.get_db().read() as conn:
        row = conn.execute("SELECT * FROM transactions").fetchone()
        saved = conn.execute("SELECT rate, source FROM exchange_rates WHERE from_currency = 'RUB'").fetchone()
    assert (row["transaction_type"], row["source_amount"], row["destination_amount"], row["commission"]) == (
        EXCHANGE, 1010000, 78125, 10000
    )
    assert Decimal(saved["rate"]) == Decimal("0.078125") and saved["source"] == "api"


def test_exchange_with_manual_rate_and_with_received_amount(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    s.send("10 000")
    s.tap_data("x:manual")
    s.send("0,08")                                       # свой курс
    assert "+800 CNY" in s.text() and "введён вручную" in s.text()
    s.tap_data("x:sum")                                  # известна сумма выдачи
    assert "Сколько CNY вам выдали за 10 000 RUB" in s.text()
    s.send("780")
    assert "+780 CNY" in s.text() and "по сумме выдачи" in s.text()
    s.tap_data("x:ok")
    assert "Обмен выполнен" in s.text()
    assert (balance_of(accounts["Карта RUB"].id), balance_of(accounts["Наличные CNY"].id)) == (3000000, 178000)
    with runtime.get_db().read() as conn:
        row = conn.execute("SELECT destination_amount, exchange_rate FROM transactions").fetchone()
    assert (row["destination_amount"], Decimal(row["exchange_rate"])) == (78000, Decimal("0.078"))


def test_exchange_can_create_destination_account_in_flow(app, trip):
    s = app.session()
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_data("x:new")
    assert "Выберите валюту счёта" in s.text()
    s.tap_text("Другая валюта")
    s.send("usd")
    s.tap_text("Банковская карта")
    s.tap_data("acct:name_skip")
    assert "Сколько RUB обменять с «Карта RUB» на «Карта USD»" in s.text()
    s.send("1 900")
    assert "+20 USD" in s.text()
    out = s.tap_data("x:ok")
    assert "Обмен выполнен" in out["text"]
    accounts = accounts_of(trip.id)
    assert balance_of(accounts["Карта USD"].id) == 2000 and balance_of(accounts["Карта RUB"].id) == 3810000


# --- Сценарий 14: перевод ---------------------------------------------------------- #
def test_scenario_14_transfer_between_accounts_in_one_currency(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("start")
    s.tap_data("menu:transfer")
    s.tap_text("Карта CNY")
    # счёт в другой валюте для перевода не предлагается
    assert s.find_text("Карта RUB") is None and s.find_text("Наличные CNY") is not None
    s.tap_text("Наличные CNY")
    out = s.send("200")
    assert "−200 CNY" in out["text"] and "+200 CNY" in out["text"]
    out = s.tap_data("x:ok")
    assert "Перевод выполнен" in out["text"]
    assert (balance_of(accounts["Карта CNY"].id), balance_of(accounts["Наличные CNY"].id)) == (270625, 120000)
    assert count_tx(tx_type=TRANSFER) == 1 and count_tx(tx_type=EXPENSE) == 0       # перевод не является расходом


# --- Сценарий 15: изменение курса --------------------------------------------------- #
def test_scenario_15_rate_change_by_hand_keeps_balances(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    out = s.command("setrate")
    assert "Текущий: 1 CNY = 12,8 RUB" in out["text"]
    assert "Предыдущий:" not in out["text"]                 # изменение ещё первое
    s.send("abc")
    assert "Не понял курс" in s.text()
    s.send("13,1")
    assert "Установить введённый вами курс?" in s.text() and "12,8 → <b>13,1</b> RUB" in s.text()
    out = s.tap_data("rate:ok")
    # 1 000 CNY × 13,1 + 2 906,25 CNY × 13,1 (→ 38 071,88) + 40 000 RUB
    assert "Курс изменён" in out["text"] and "Эквивалент в RUB: 91 171,88 RUB" in out["text"]
    assert current_trip().accounting_rate == Decimal("13.1")
    assert {name: balance_of(a.id) for name, a in accounts.items()} == {
        "Наличные CNY": 100000, "Карта CNY": 290625, "Карта RUB": 4000000,
    }
    assert count_tx(tx_type=RATE_CHANGE) == 1
    out = s.command("setrate")
    assert "Предыдущий: 12,8 RUB" in out["text"]           # история курсов сохраняется


def test_rate_change_from_api_records_source(app, trip):
    s = app.session()
    s.command("setrate")
    assert app.api.calls == []
    out = s.tap_data("rate:api")
    assert app.api.calls[-1] == (Decimal(1000), "CNY", "RUB")
    assert "Установить актуальный курс из сервиса?" in out["text"]
    s.tap_data("rate:ok")
    with runtime.get_db().read() as conn:
        rows = conn.execute("SELECT source FROM exchange_rates ORDER BY id").fetchall()
    assert [row["source"] for row in rows] == ["api", "api"]


def test_rate_section_is_inactive_without_currency_exchange(app):
    seed_trip(name="Дом", destination="RUB", rate="1")
    s = app.session()
    out = s.command("setrate")
    assert "всегда 1:1" in out["text"] and count_tx(tx_type=RATE_CHANGE) == 0
