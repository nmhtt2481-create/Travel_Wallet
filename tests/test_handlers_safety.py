"""Обработчики: надёжность и безопасность — сценарии 20–27 ТЗ и согласованные решения.

Перезапуск бота с восстановлением диалога, повторное нажатие кнопок,
недостаток средств, недоступность сервиса курсов, некорректный ввод,
изоляция пользователей, одновременные операции и оценка третьей валюты.
"""

from __future__ import annotations

import threading
from decimal import Decimal

import pytest

import current_api
import runtime
import wallet_service as ws
from dialog import load_state, save_state
from harness import ALICE, BOB, accounts_of, balance_of, count_tx, seed_trip
from models import EXPENSE, EXCHANGE, RATE_CHANGE, REVERSAL, TOPUP, CASH


@pytest.fixture
def trip(app):
    return seed_trip()


def spend(s, amount: str = "100", account: str = "Наличные CNY") -> None:
    s.send(amount)
    s.tap_text(account)
    s.tap_data("exp:ok")


def trip_id_of_current_user(telegram_id: int = ALICE) -> int:
    with runtime.get_db().read() as conn:
        return ws.active_trip(conn, ws.get_or_create_user(conn, telegram_id, None)).id


def state_exists(telegram_id: int = ALICE) -> bool:
    with runtime.get_db().read() as conn:
        return conn.execute("SELECT COUNT(*) FROM user_states WHERE telegram_id = ?", (telegram_id,)).fetchone()[0] == 1


# --- Сценарий 20: изоляция пользователей ---------------------------------------- #
def test_scenario_20_users_are_isolated(app, trip):
    alice_accounts = accounts_of(trip.id)
    bob = app.session(BOB)
    out = bob.command("start")
    assert "Создать путешествие" in "".join(text for text, _ in out["buttons"])
    assert bob.find_data("menu:trips") is None                # у Боба нет путешествий
    out = bob.send("100")
    assert "нет активного путешествия" in out["text"].lower()

    # Bob пытается открыть, посмотреть, завершить и удалить путешествие Alice по его идентификатору
    out = bob.replay(f"trips:open:{trip.id}")
    assert "Путешествие не найдено" in out["text"]
    out = bob.replay(f"hist:page:{trip.id}:1:a.0.0.---")
    assert "Путешествие не найдено" in out["text"]
    for data in (f"trips:delete:{trip.id}", f"trips:finish:{trip.id}", f"hist:undo:1:{trip.id}:1:a.0.0.---"):
        bob.replay(data)
        assert "Путешествие не найдено" in ((bob.answers()[-1] or "") + bob.text()), data
    for forged in (f"trips:yes:{trip.id}", "trips:yes:000000000000", "hist:ux:000000000000"):
        bob.replay(forged)                                    # подтверждение чужого диалога
        assert "неактуально" in (bob.answers()[-1] or ""), forged
    alice_account = alice_accounts["Наличные CNY"].id
    out = bob.replay(f"top:acct:{alice_account}:000000000000")
    assert "неактуально" in (bob.answers()[-1] or "")
    out = bob.send("100")                                    # у Bob по-прежнему нет путешествия
    assert "нет активного путешествия" in out["text"].lower()

    with runtime.get_db().read() as conn:
        alice = ws.get_or_create_user(conn, ALICE, None)
        bob_user = ws.get_or_create_user(conn, BOB, None)
        assert ws.get_trip(conn, alice.id, trip.id) is not None
        assert ws.get_trip(conn, bob_user.id, trip.id) is None
        assert ws.get_account(conn, bob_user.id, alice_account) is None
        assert len(ws.list_accounts(conn, trip.id)) == 3
    assert balance_of(alice_account) == 100000


# --- Сценарий 21: перезапуск с восстановлением состояния --------------------------- #
def test_scenario_21_restart_restores_unfinished_expense(app, trip):
    s = app.session()
    out = s.send("100")
    assert "Чем оплатили?" in out["text"]
    assert state_exists()

    app.restart()                                            # новый процесс: у бота нет никакой памяти
    s = app.session()
    out = s.command("start")
    assert "У вас есть незавершённое действие: «Расход: выбор счёта»" in out["text"]
    out = s.tap_data("dlg:resume")
    assert "Сумма: <b>100 CNY</b> = 1 280 RUB" in out["text"] and "Чем оплатили?" in out["text"]
    s.tap_text("Наличные CNY")
    s.tap_data("exp:ok")
    assert count_tx(tx_type=EXPENSE) == 1
    assert balance_of(accounts_of(trip.id)["Наличные CNY"].id) == 90000
    assert not state_exists()


def test_restart_restores_unfinished_trip_creation_and_exchange(app, trip):
    s = app.session()
    s.command("newtrip")
    s.tap_data("tr:skip")
    s.send("Россия")
    s.send("Китай")
    app.restart()
    s = app.session()
    s.command("start")
    s.tap_data("dlg:resume")
    assert "Валюты путешествия" in s.text()
    s.tap_data("tr:currencies_ok")
    s.send("100 000")
    assert "1 CNY = 12,8 RUB" in s.text()

    # незавершённый обмен тоже переживает перезапуск
    s = app.session()
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    s.send("10 000")
    assert "Подтвердить" in "".join(text for text, _ in s.buttons())
    app.restart()
    s = app.session()
    out = s.command("start")
    assert "«Обмен: подтверждение»" in out["text"]
    out = s.tap_data("dlg:resume")
    assert "Зачисление: +781,25 CNY" in out["text"]
    s.tap_data("x:ok")
    assert count_tx(tx_type=EXCHANGE) == 1


def test_unfinished_action_can_be_cancelled_from_start(app, trip):
    s = app.session()
    s.send("100")
    s.command("start")
    out = s.tap_data("dlg:cancel")
    assert "Мой кошелёк — Китай" in out["text"] and not state_exists()
    s.send("100")
    out = s.command("cancel")
    assert "Мой кошелёк — Китай" in out["text"] and not state_exists()
    out = s.command("cancel")
    assert "Нечего отменять" in out["text"]


def test_command_resets_unfinished_action(app, trip):
    s = app.session()
    s.send("100")
    s.command("topup")
    sent = [entry["text"] for entry in app.driver.rec.out]
    assert "Незавершённое действие отменено." in sent[-2]
    assert "На какой счёт зачислить деньги?" in sent[-1]
    assert count_tx() == 0


def leave_mid_request(name: str, **changes) -> None:
    """Имитирует перезапуск бота в момент запроса курса: в состоянии осталась отметка «идёт запрос»."""
    with runtime.get_db().transaction() as conn:
        state = load_state(conn, ALICE)
        data = dict(state.data, loading=True, loader="previous-process", error=None)
        data.update(changes)
        save_state(conn, ALICE, name, data)


def test_restart_during_exchange_rate_request_offers_to_repeat_it(app, trip):
    """Дефект независимой проверки: после перезапуска диалог застревал на «Запрашиваю курс…»."""
    s = app.session()
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    leave_mid_request("x:rate", amount=1000000, commission=0)
    app.restart()
    s = app.session()
    out = s.command("start")
    assert "«Обмен: подтверждение»" in out["text"]
    out = s.tap_data("dlg:resume")
    assert "Запрос курса прерван перезапуском бота" in out["text"]
    labels = [text for text, _ in s.buttons()]
    assert "🔁 Повторить запрос" in labels and "✏️ Свой курс" in labels
    assert "Подтвердить" not in labels and "Запрашиваю курс" not in out["text"]
    out = s.send("что-то")                                    # текст тоже не возвращает «зависший» экран
    assert "Запрашиваю курс" not in out["text"]
    assert "🔁 Повторить запрос" in "".join(text for text, _ in out["buttons"])
    out = s.tap_data("x:retry")
    assert "Подтвердить" in "".join(text for text, _ in s.buttons())
    s.tap_data("x:ok")
    assert count_tx(tx_type=EXCHANGE) == 1


def test_restart_during_trip_creation_rate_request_offers_to_repeat_it(app):
    s = app.session()
    s.command("newtrip")
    s.tap_data("tr:skip")
    s.send("Россия")
    s.send("Китай")
    s.tap_data("tr:currencies_ok")
    leave_mid_request("trip:rate", initial=10000000, rate=None, rate_source=None, converted=None)
    app.restart()
    s = app.session()
    s.command("start")
    out = s.tap_data("dlg:resume")
    assert "Запрос курса прерван перезапуском бота" in out["text"]
    labels = [text for text, _ in s.buttons()]
    assert "🔁 Повторить запрос" in labels and "✏️ Ввести курс вручную" in labels
    assert "Принять курс" not in labels
    out = s.tap_data("tr:rate_api")
    assert "1 CNY = 12,8 RUB" in out["text"]
    s.tap_data("tr:rate_ok")


# --- Сценарий 22: повторное нажатие inline-кнопки ----------------------------------- #
def test_scenario_22_double_tap_on_confirm_posts_once(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.send("100")
    s.tap_text("Наличные CNY")
    data = s.find_data("exp:ok")
    out = s.tap_data("exp:ok")
    assert "Расход учтён" in out["text"]
    s.replay(data)                                           # то же нажатие ещё раз
    s.replay(data)
    assert "неактуально" in (s.answers()[-1] or "")
    assert count_tx(tx_type=EXPENSE) == 1
    assert balance_of(accounts["Наличные CNY"].id) == 90000
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ledger_entries").fetchone()[0] == 1


def test_double_tap_on_exchange_topup_and_trip_creation(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    s.send("10 000")
    data = s.find_data("x:ok")
    s.tap_data("x:ok")
    s.replay(data)
    assert count_tx(tx_type=EXCHANGE) == 1 and balance_of(accounts["Карта RUB"].id) == 3000000

    s.command("topup")
    s.tap_text("Наличные CNY")
    s.send("500")
    data = s.find_data("top:ok")
    s.tap_data("top:ok")
    s.replay(data)
    assert count_tx(tx_type=TOPUP) == 1

    s.command("newtrip")
    s.tap_data("tr:skip")
    s.send("Россия")
    s.send("Япония")
    s.tap_data("tr:currencies_ok")
    s.send("10 000")
    s.tap_data("tr:rate_ok")
    s.tap_data("tr:exchange_all")
    s.tap_data("tr:cash_all:d")
    data = s.find_data("tr:create")
    s.tap_data("tr:create")
    s.replay(data)
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM trips").fetchone()[0] == 2   # Китай и Япония — не три


def test_stale_button_of_older_flow_does_nothing(app, trip):
    s = app.session()
    s.send("100")
    old_account_button = s.find_data("exp:acct")
    old_cancel = s.find_data("dlg:cancel")
    s.command("cancel")                                      # первый расход отменён
    s.send("50")                                             # начат новый расход — другой nonce
    s.replay(old_account_button)
    assert "неактуально" in (s.answers()[-1] or "")
    assert state_exists()                                    # новый расход не пострадал
    s.replay(old_cancel)
    assert state_exists()
    s.tap_text("Наличные CNY")
    s.tap_data("exp:ok")
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT amount FROM transactions").fetchone()[0] == 5000


# --- Одноразовые подтверждения необратимых действий ------------------------------------- #
def active_trip_of_alice():
    with runtime.get_db().read() as conn:
        return ws.active_trip(conn, ws.get_or_create_user(conn, ALICE, None))


def test_old_delete_button_cannot_delete_a_new_trip(app, trip):
    """Дефект независимой проверки: номер удалённого путешествия доставался новому, и старая
    кнопка «Да, удалить» удаляла уже другое путешествие."""
    s = app.session()
    s.command("switch")
    s.tap_text("Китай")
    s.tap_text("Удалить путешествие")
    old_yes = s.find_data("trips:yes")
    s.tap_text("Да, удалить")
    assert "удалено вместе со счетами и историей" in s.text()
    turkey = seed_trip(name="Турция", destination="TRY", rate="2.6",
                       accounts=((CASH, "Наличные TRY", "TRY", 100000),))
    assert turkey.id != trip.id                               # номер не переиспользуется
    spend(s, "50", account="Наличные TRY")                    # в новом путешествии есть история
    s.replay(old_yes)                                        # кнопка из старого сообщения
    assert "неактуально" in (s.answers()[-1] or "")
    assert active_trip_of_alice().id == turkey.id and count_tx(trip_id=turkey.id) == 1


def test_old_finish_button_does_not_finish_a_resumed_trip(app, trip):
    s = app.session()
    s.command("switch")
    s.tap_text("Китай")
    s.tap_text("Завершить путешествие")
    old_yes = s.find_data("trips:yes")
    s.tap_text("Да, завершить")
    assert "завершено" in s.text().lower()
    s.tap_data("menu:trips")
    s.tap_text("Китай")
    s.tap_text("Возобновить")
    assert "Мой кошелёк — Китай" in s.text()
    s.replay(old_yes)
    assert "неактуально" in (s.answers()[-1] or "")
    assert active_trip_of_alice() is not None
    # отказ и подтверждение из одного экрана не смешиваются с другим диалогом
    s.command("switch")
    s.tap_text("Китай")
    s.tap_text("Завершить путешествие")
    s.tap_text("◀️ Назад")
    assert "🧳 <b>Китай</b> · ✅ текущее" in s.text() and not state_exists()


def test_old_undo_button_cannot_reverse_another_operation(app, trip):
    """Дефект независимой проверки: старая «Да, отменить» отменяла операцию нового путешествия."""
    s = app.session()
    spend(s, "100")
    s.command("history")
    s.tap_text("Расход: −100 CNY")
    s.tap_data("hist:undo")
    old_yes = s.find_data("hist:ux")
    out = s.tap_data("hist:ux")
    assert "Операция отменена" in out["text"]
    spend(s, "200")                                           # новая операция
    s.replay(old_yes)
    assert "неактуально" in (s.answers()[-1] or "")
    assert count_tx(tx_type=REVERSAL) == 1 and count_tx(tx_type=EXPENSE) == 2
    assert balance_of(accounts_of(trip.id)["Наличные CNY"].id) == 80000


def test_open_confirmation_survives_restart_and_is_one_shot(app, trip):
    s = app.session()
    s.command("switch")
    s.tap_text("Китай")
    s.tap_text("Удалить путешествие")
    yes = s.find_data("trips:yes")
    app.restart()
    s = app.session()
    out = s.command("start")
    assert "«Подтверждение действия с путешествием»" in out["text"]
    out = s.tap_data("dlg:resume")
    assert "Удалить путешествие «Китай»?" in out["text"]
    s.replay(yes)                                            # экран был открыт — подтверждение действует
    assert "удалено вместе со счетами и историей" in s.text()
    s.replay(yes)
    assert "неактуально" in (s.answers()[-1] or "")
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sqlite_sequence WHERE name = 'trips'").fetchone()[0] == 1


# --- Сценарий 23: недостаток средств -------------------------------------------------- #
def test_scenario_23_insufficient_funds(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    out = s.send("2000")                                     # наличных 1 000 CNY — мало
    labels = [text for text, _ in s.buttons()]
    cash_label = next(label for label in labels if "Наличные CNY" in label)
    assert "⚠️ недостаточно средств" in cash_label
    s.tap_text("Наличные CNY")
    assert "Недостаточно средств на «Наличные CNY»" in (s.answers()[-1] or "")
    assert "есть 1 000 CNY, нужно 2 000 CNY" in (s.answers()[-1] or "")
    assert "Чем оплатили?" in s.text()                        # предложено выбрать другой счёт
    out = s.tap_text("Карта RUB")
    assert "Спишется 25 600 RUB (на счёте 40 000 RUB)" in out["text"]
    s.tap_data("exp:ok")
    assert count_tx(tx_type=EXPENSE) == 1 and balance_of(accounts["Карта RUB"].id) == 1440000


def test_insufficient_funds_in_exchange_and_transfer(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("exchange")
    s.tap_text("Наличные CNY")
    s.tap_text("Карта RUB")
    out = s.send("5000")                                     # больше, чем есть на счёте
    assert "На счёте «Наличные CNY» только 1 000 CNY" in out["text"]
    assert count_tx() == 0
    s.command("transfer")
    s.tap_text("Карта CNY")
    s.tap_text("Наличные CNY")
    out = s.send("2906,26")                                  # на 1 цент больше остатка
    assert "На счёте «Карта CNY» только 2 906,25 CNY" in out["text"]
    assert count_tx() == 0 and balance_of(accounts["Карта CNY"].id) == 290625
    s.send("2906,25")
    s.tap_data("x:ok")
    assert balance_of(accounts["Карта CNY"].id) == 0


def test_reversal_is_refused_when_money_is_already_spent(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("topup")
    s.tap_text("Наличные CNY")
    s.send("500")
    s.tap_data("top:ok")                                     # 1 500 CNY
    spend(s, "1400")                                         # остаётся 100 CNY — меньше пополнения
    s.command("history")
    s.tap_text("Пополнение")
    s.tap_data("hist:undo")
    s.tap_data("hist:ux")
    assert "Недостаточно средств" in (s.answers()[-1] or "")
    assert count_tx(tx_type=REVERSAL) == 0 and balance_of(accounts["Наличные CNY"].id) == 10000


def test_expense_that_rounds_to_zero_on_every_account_is_refused(app, trip):
    """Дефект независимой проверки: расход, списание которого округлялось до нуля, ломал проводку."""
    s = app.session()
    out = s.send("1 IDR Кофе")
    assert "Нет счёта, которым можно оплатить" in out["text"]          # курса IDR ещё нет
    out = s.tap_data("exp:rate")                                      # курс получен — суммы всё равно мало
    assert "Сумма слишком мала: в валюте счетов она округляется до нуля." in out["text"]
    assert not [data for data in s.datas() if data.startswith("exp:acct")]
    out = s.tap_text("❌ Отмена")
    assert "Мой кошелёк — Китай" in out["text"] and count_tx() == 0 and not state_exists()
    out = s.send("10 000 IDR Кофе")                                   # достаточная сумма проходит
    assert "Карта RUB" in "".join(text for text, _ in out["buttons"])


# --- Сценарий 24: недоступность API ------------------------------------------------------ #
def test_scenario_24_api_down_during_trip_creation_offer_retry_and_manual_rate(app):
    s = app.session()
    app.api.failure = current_api.NetworkError("Сервис недоступен")
    s.command("newtrip")
    s.tap_data("tr:skip")
    s.send("Россия")
    s.send("Китай")
    s.tap_data("tr:currencies_ok")
    out = s.send("100 000")
    assert "Сервис курсов сейчас недоступен" in out["text"]
    labels = [text for text, _ in s.buttons()]
    assert "🔁 Повторить запрос" in labels and "✏️ Ввести курс вручную" in labels
    assert count_tx() == 0

    app.api.failure = None
    out = s.tap_data("tr:rate_api")                          # повтор запроса
    assert "1 CNY = 12,8 RUB" in out["text"]
    assert len(app.api.calls) == 2

    app.api.failure = current_api.RateLimitError("429")
    s.tap_data("tr:rate_manual")                             # лимит запросов — вводим курс вручную
    out = s.send("12,5")
    assert "какую часть обменять" in out["text"]
    s.tap_data("tr:exchange_all")
    s.tap_data("tr:cash_all:d")
    s.tap_data("tr:create")
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT accounting_rate FROM trips").fetchone()[0] == "12.5"


def test_api_errors_are_explained_without_retry_for_bad_key(app, trip):
    s = app.session()
    app.api.failure = current_api.AuthenticationError("неверный ключ")
    out = s.command("setrate")
    out = s.tap_data("rate:api")
    assert "отклонил API-ключ" in out["text"]
    assert s.find_data("rate:api") is not None                # остаётся ввод вручную и кнопка повтора на шаге ввода
    app.api.failure = current_api.MissingAPIKeyError("нет ключа")
    out = s.tap_data("rate:api")
    assert "не настроен API-ключ" in out["text"]
    app.api.failure = current_api.CurrencyNotSupportedError("x", currency="XXX")
    out = s.tap_data("rate:api")
    assert "не поддерживает валюту (XXX)" in out["text"]


def test_api_down_during_exchange_manual_rate_still_works(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    app.api.failure = current_api.APITimeoutError("тайм-аут")
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    out = s.send("10 000")
    assert "Сервис курсов сейчас недоступен" in out["text"]
    assert "Подтвердить" not in [text for text, _ in s.buttons()]
    out = s.tap_data("x:sum")
    out = s.send("775")
    assert "+775 CNY" in out["text"]
    s.tap_data("x:ok")
    assert (balance_of(accounts["Карта RUB"].id), balance_of(accounts["Наличные CNY"].id)) == (3000000, 177500)
    with runtime.get_db().read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM exchange_rates WHERE from_currency = 'RUB'").fetchone()[0] == 0


# --- Сценарий 25: некорректный ввод ---------------------------------------------------------- #
def test_scenario_25_invalid_user_input(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    for text, fragment in (("abc", "Отправьте сумму"), ("привет", "Отправьте сумму"), ("-100", "Не понял сумму"),
                           ("0", "Не понял сумму"), ("1.2.3", "Не понял сумму"), ("100,505", "не больше 2 знаков")):
        out = s.send(text)
        assert fragment in out["text"], (text, out["text"])
    assert count_tx() == 0 and not state_exists()

    s.command("topup")
    s.tap_text("Наличные CNY")
    for text in ("0", "-5", "двадцать"):
        out = s.send(text)
        assert "⚠️" in out["text"]
    s.send("500")
    out = s.tap_data("top:cancel")
    assert "Пополнение отменено" in out["text"] and count_tx() == 0

    s.command("setrate")
    for text in ("0", "-1", "abc"):
        out = s.send(text)
        assert "⚠️" in out["text"]
    s.tap_data("dlg:cancel")
    assert count_tx() == 0 and not state_exists()
    assert {name: balance_of(a.id) for name, a in accounts.items()} == {
        "Наличные CNY": 100000, "Карта CNY": 290625, "Карта RUB": 4000000,
    }


def test_unknown_button_is_handled_gracefully(app, trip):
    s = app.session()
    s.command("start")
    s.replay("nope:whatever")
    assert "Эта кнопка не действует" in (s.answers()[-1] or "")
    s.replay("")
    assert len(s.answers()) >= 2


def test_forged_callback_data_is_rejected_without_crash(app, trip):
    """Дефект независимой проверки: искажённые данные кнопки вызывали необработанное исключение."""
    s = app.session()
    spend(s, "100")
    s.command("history")
    forged = (
        "trips", "trips:open:abc", "trips:open:99999999999999999999999", "trips:list:extra",
        "hist:page:abc:1:a.0.0.---", "hist:ft:1", "hist:view:1:abc:1:a.0.0.---",
        "hist:page:1:1:a.0.0.<b>x", "hist:set:c:<i>:1:1:a.0.0.---", "hist:ux:zzz", "hist:uno:zzz",
        "hist:filters", "bal:rate:usd", "bal:rate:<b>", "x:src:abc:zzz", "top:acct:abc:zzz",
        "exp:acct:abc:zzz", "tr:pick:home", "set:tzz:abc", "trips:yes:zzz", "trips:no:zzz", "menu:",
    )
    for data in forged:
        s.replay(data)
    for data in ("trips", "trips:open:abc", "hist:ft:1", "bal:rate:<b>"):
        s.replay(data)
        assert "Эта кнопка не действует" in (s.answers()[-1] or ""), data
    s.command("cancel")
    out = s.command("start")                                 # после подделанных нажатий бот работает
    assert "Мой кошелёк — Китай" in out["text"]
    assert count_tx() == 1 and balance_of(accounts_of(trip.id)["Наличные CNY"].id) == 90000


def test_unrealistic_rate_is_refused_politely(app, trip):
    """Дефект независимой проверки: огромный курс приводил к сбою вычислений."""
    s = app.session()
    s.command("setrate")
    out = s.send("999999999999999")
    assert "Курс слишком велик" in out["text"]
    out = s.send("13,1")
    assert "Установить" in "".join(text for text, _ in out["buttons"])
    s.tap_data("rate:ok")
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    s.send("10 000")
    out = s.tap_data("x:manual")
    out = s.send("1000000000000")
    assert "Курс слишком велик" in out["text"]
    s.tap_data("dlg:cancel")
    assert count_tx(tx_type=EXCHANGE) == 0 and count_tx(tx_type=RATE_CHANGE) == 1


# --- Решение №2: третья валюта оценивается по сохранённому курсу ------------------------------ #
def test_decision_2_third_currency_is_valued_after_rate_request(app, trip):
    s = app.session()
    s.command("topup")
    s.tap_data("top:new")
    s.tap_text("Другая валюта")
    s.send("usd")
    s.tap_text("Наличные")
    s.tap_data("acct:name_skip")
    s.send("100")
    s.tap_data("top:ok")
    usd = accounts_of(trip.id)["Наличные USD"]
    assert balance_of(usd.id) == 10000

    out = s.command("wallet")
    assert "Наличные USD: <b>100 USD</b> — нет курса" in out["text"]
    assert "запросите курс в разделе «Баланс»" in out["text"]
    out = s.command("balance")
    out = s.tap_data("bal:rate:USD")
    assert app.api.calls[-1] == (Decimal(1000), "USD", "RUB")
    assert "Наличные USD: 100 USD = 9 500 RUB" in out["text"]
    assert "Общая стоимость: <b>99 500 RUB</b>" in out["text"]
    out = s.command("wallet")
    assert "Наличные USD: <b>100 USD</b> ≈ 9 500 RUB" in out["text"]
    assert s.find_data("bal:rate") is None                   # курс сохранён — повторный запрос не нужен

    # курс сохранён: расход в USD теперь оценивается без обращения к API
    calls_before = len(app.api.calls)
    out = s.send("10 usd Кофе")
    assert "Сумма: <b>10 USD</b> = 950 RUB" in out["text"]
    assert len(app.api.calls) == calls_before


def test_balance_rate_request_failure_offers_retry(app, trip):
    s = app.session()
    with runtime.get_db().transaction() as conn:
        current = ws.require_trip(conn, ws.get_or_create_user(conn, ALICE, None).id, trip.id)
        ws.create_account(conn, current.id, name="Наличные USD", account_type=CASH, currency="USD", initial_balance=10000)
    app.api.failure = current_api.NetworkError("down")
    s.command("balance")
    out = s.tap_data("bal:rate:USD")
    assert "Сервис курсов сейчас недоступен" in out["text"]
    assert s.find_data("bal:rate:USD") is not None
    app.api.failure = None
    out = s.tap_data("bal:rate:USD")
    assert "= 9 500 RUB" in out["text"]


def test_old_balance_rate_button_does_not_spend_api_quota(app, trip):
    """Дефект независимой проверки: кнопка «Запросить курс» из старого сообщения каждый раз
    обращалась к сервису и расходовала квоту."""
    s = app.session()
    with runtime.get_db().transaction() as conn:
        current = ws.require_trip(conn, ws.get_or_create_user(conn, ALICE, None).id, trip.id)
        ws.create_account(conn, current.id, name="Наличные USD", account_type=CASH, currency="USD",
                          initial_balance=10000)
    s.command("balance")
    old_button = s.find_data("bal:rate:USD")
    s.tap_data("bal:rate:USD")
    assert len(app.api.calls) == 1
    for _ in range(3):
        s.replay(old_button)
    assert len(app.api.calls) == 1
    assert "уже сохранён" in (s.answers()[-1] or "")
    assert "Наличные USD: 100 USD = 9 500 RUB" in s.text()


# --- Сценарий 27: одновременные операции ---------------------------------------------------------- #
def run_threads(count: int, worker) -> list[BaseException]:
    errors: list[BaseException] = []
    lock = threading.Lock()

    def wrapped(index: int) -> None:
        try:
            worker(index)
        except BaseException as exc:  # pragma: no cover - регистрируется для диагностики
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=wrapped, args=(index,)) for index in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return errors


def test_scenario_27_same_confirmation_pressed_concurrently_posts_once(app, trip):
    """Восемь потоков одновременно нажимают одну и ту же кнопку «Да, учесть»."""
    accounts = accounts_of(trip.id)
    s = app.session()
    s.send("100")
    s.tap_text("Наличные CNY")
    data = s.find_data("exp:ok")
    errors = run_threads(8, lambda index: app.session(ALICE).replay(data))
    assert not errors
    assert count_tx(tx_type=EXPENSE) == 1
    assert balance_of(accounts["Наличные CNY"].id) == 90000


def test_scenario_27_concurrent_users_each_post_exactly_one_expense(tmp_path):
    """Шесть пользователей одновременно записывают расходы — у каждого ровно один."""
    import harness

    application = harness.App(str(tmp_path / "concurrent.db"))
    try:
        users = list(range(501, 507))
        for telegram_id in users:
            seed_trip(telegram_id=telegram_id, name=f"Поездка {telegram_id}")

        def record(telegram_id: int) -> None:
            own = application.session(telegram_id)
            own.send("100")
            own.tap_text("Наличные CNY")
            own.tap_data("exp:ok")
            assert "Расход учтён" in own.text()

        errors = run_threads(len(users), lambda index: record(users[index]))
        assert not errors
        for telegram_id in users:
            with runtime.get_db().read() as conn:
                user = ws.get_or_create_user(conn, telegram_id, None)
                trip_of_user = ws.active_trip(conn, user)
            cash = next(a for a in ws.list_accounts(conn, trip_of_user.id) if a.name == "Наличные CNY")
            assert balance_of(cash.id) == 90000, telegram_id
            assert count_tx(trip_id=trip_of_user.id) == 1, telegram_id
    finally:
        application.close()
