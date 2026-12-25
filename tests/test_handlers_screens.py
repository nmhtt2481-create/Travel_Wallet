"""Обработчики: главный экран, баланс, история с фильтрами и отменой, путешествия и настройки.

Номера сценариев соответствуют пункту 19 ТЗ. Сеть не используется.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal
from html.parser import HTMLParser

import pytest

import runtime
import wallet_service as ws
from harness import ALICE, accounts_of, balance_of, count_tx, seed_trip
from models import CASH, EXPENSE, REVERSAL, TX_REVERSED


@pytest.fixture
def trip(app):
    return seed_trip()


def spend(s, amount: str = "100", account: str = "Наличные CNY", comment: str | None = None) -> None:
    s.send(amount + (f" {comment}" if comment else ""))
    s.tap_text(account)
    s.tap_data("exp:ok")


def transaction_id(tx_type: str) -> int:
    with runtime.get_db().read() as conn:
        return conn.execute(
            "SELECT id FROM transactions WHERE transaction_type = ? ORDER BY id LIMIT 1", (tx_type,)
        ).fetchone()[0]


def active_trip_id() -> int:
    with runtime.get_db().read() as conn:
        return ws.active_trip(conn, ws.get_or_create_user(conn, ALICE, None)).id


# --- Главный экран и баланс ---------------------------------------------------- #
def test_main_screen_shows_all_ten_menu_sections_and_balances(app, trip):
    s = app.session()
    out = s.command("start")
    assert "Мой кошелёк — Китай" in out["text"]
    assert "RUB → CNY · 1 CNY = 12,8 RUB" in out["text"]
    for fragment in ("Наличные CNY: <b>1 000 CNY</b> ≈ 12 800 RUB",
                     "Карта CNY: <b>2 906,25 CNY</b> ≈ 37 200 RUB",
                     "Карта RUB: <b>40 000 RUB</b>",
                     "Всего в RUB: <b>90 000 RUB</b>",
                     "В валюте назначения: 7 031,25 CNY"):
        assert fragment in out["text"], out["text"]
    datas = s.datas()
    for section in ("wallet", "balance", "expenses", "exchange", "topup", "transfer", "rate", "trips", "newtrip",
                    "settings"):
        assert f"menu:{section}" in datas, section


def test_wallet_lists_recent_operations(app, trip):
    s = app.session()
    spend(s, "100", comment="Обед")
    spend(s, "30", comment="Такси")
    out = s.command("wallet")
    assert "Последние операции:" in out["text"]
    assert "• Такси: −30 CNY = 384 RUB" in out["text"] and "• Обед: −100 CNY = 1 280 RUB" in out["text"]


def test_balance_screen_totals(app, trip):
    s = app.session()
    out = s.command("balance")
    assert "Баланс — Китай" in out["text"]
    for fragment in ("Наличные CNY: 1 000 CNY = 12 800 RUB",
                     "Карта RUB: 40 000 RUB",
                     "В валюте назначения: <b>7 031,25 CNY</b>",
                     "в том числе 40 000 RUB ≈ 3 125 CNY",
                     "Остаток в домашней валюте: 40 000 RUB",
                     "Общая стоимость: <b>90 000 RUB</b>"):
        assert fragment in out["text"], fragment
    s.tap_data("menu")
    assert "Мой кошелёк — Китай" in s.text()


def test_every_section_has_a_way_back_to_menu(app, trip):
    s = app.session()
    s.command("start")
    for section in ("balance", "expenses", "settings"):
        s.tap_data(f"menu:{section}")
        out = s.home()
        assert "Мой кошелёк — Китай" in out["text"], section
    s.tap_data("menu:trips")
    assert "Мой кошелёк — Китай" in s.home()["text"]


# --- Сценарии 16 и 17: история и отмена ------------------------------------------ #
def test_scenario_17_history_lists_all_operation_types_with_details(app, trip):
    s = app.session()
    spend(s, "100", comment="Обед")                       # расход
    s.command("topup")
    s.tap_text("Наличные CNY")
    s.send("500")
    s.tap_data("top:ok")                                  # пополнение
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    s.send("10 000")
    s.tap_data("x:ok")                                    # обмен
    s.command("setrate")
    s.send("13,1")
    s.tap_data("rate:ok")                                 # изменение курса
    s.command("transfer")
    s.tap_text("Карта CNY")
    s.tap_text("Наличные CNY")
    s.send("200")
    s.tap_data("x:ok")                                    # перевод

    out = s.command("history")
    assert "История — Китай" in out["text"] and "Операций: 5 · страница 1/1" in out["text"]
    labels = [text for text, _ in s.buttons()]
    assert "Перевод: −200 CNY → +200 CNY" in labels
    assert "Курс: 12,8 → 13,1 RUB за 1 CNY" in labels
    assert "Обмен: −10 000 RUB → +781,25 CNY" in labels
    assert "Пополнение «Наличные CNY»: +500 CNY" in labels
    assert "Обед: −100 CNY" in labels

    # карточка расхода
    s.tap_text("Обед")
    out_text = s.text()
    assert "<b>Расход</b>" in out_text and "Сумма: <b>100 CNY</b> = 1 280 RUB" in out_text
    assert "Комментарий: Обед" in out_text and "Оплачено со счёта: «Наличные CNY»" in out_text
    assert "В домашней валюте на момент операции: 1 280 RUB" in out_text
    assert f"№ {transaction_id(EXPENSE)}" in out_text
    s.tap_data("hist:page")
    s.tap_text("Обмен")
    assert "<b>Обмен валюты</b>" in s.text() and "Курс: 1 RUB = 0,078125 CNY" in s.text()
    s.tap_data("hist:page")
    s.tap_text("Курс:")
    assert "<b>Изменение курса</b>" in s.text() and "12,8 → <b>13,1</b> RUB" in s.text()


def test_history_filters_by_type_account_currency_and_period(app, trip):
    s = app.session()
    spend(s, "100", comment="Обед")
    spend(s, "200", account="Карта RUB")                   # 200 CNY с рублёвой карты
    s.command("topup")
    s.tap_text("Наличные CNY")
    s.send("500")
    s.tap_data("top:ok")

    s.command("history")
    assert "Тип: все · Счёт: все · Период: всё время · Валюта: все" in s.text()

    s.tap_data("hist:filters")
    s.tap_data("hist:ft")
    out = s.tap_data("hist:set:t:e")
    assert "Операций: 2" in out["text"] and "Тип: расходы" in out["text"]
    assert "Пополнение" not in [text for text, _ in s.buttons()]

    s.tap_data("hist:filters")
    s.tap_data("hist:fa")
    out = s.tap_text("Счёт: Карта RUB")
    assert "Операций: 1" in out["text"] and "Счёт: Карта RUB" in out["text"]

    s.tap_data("hist:filters")
    s.tap_data("hist:fc")
    out = s.tap_data("hist:set:c:RUB")
    assert "Операций: 1" in out["text"] and "Валюта: RUB" in out["text"]

    s.tap_data("hist:filters")
    s.tap_data("hist:fp")
    out = s.tap_data("hist:set:p:d")
    assert "Период: сегодня" in out["text"] and "Операций: 1" in out["text"]
    s.tap_data("hist:filters")
    s.tap_data("hist:fp")
    s.tap_data("hist:custom")
    out = s.send("32.13.2026")
    assert "Не понял период" in out["text"]
    # свой период, в который попадают все операции
    year = datetime.now().year
    out = s.send(f"01.01.{year}-31.12.{year}")
    assert f"Период: 01.01.{year}–31.12.{year}" in out["text"] and "Операций: 1" in out["text"]

    # снимаем остальные фильтры — остаются все три операции
    for chooser, value in (("hist:ft", "hist:set:t:a"), ("hist:fa", "hist:set:a:0"), ("hist:fc", "hist:set:c:---")):
        s.tap_data("hist:filters")
        s.tap_data(chooser)
        out = s.tap_data(value)
    assert "Операций: 3" in out["text"]


def test_history_paginates(app, trip):
    s = app.session()
    for index in range(7):
        spend(s, "10", comment=f"Расход {index + 1}")
    out = s.command("history")
    assert "Операций: 7 · страница 1/2" in out["text"]
    assert len([data for _, data in s.buttons() if data.startswith("hist:view")]) == 6
    assert s.find_data("hist:page") is not None and "▶️" in [text for text, _ in s.buttons()]
    s.tap_text("▶️")
    assert "страница 2/2" in s.text()
    assert len([data for _, data in s.buttons() if data.startswith("hist:view")]) == 1
    s.tap_text("◀️")
    assert "страница 1/2" in s.text()


def test_scenario_16_cancel_operation_by_reversal(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    spend(s, "100", comment="Обед")
    assert balance_of(accounts["Наличные CNY"].id) == 90000
    expense_id = transaction_id(EXPENSE)

    s.command("history")
    s.tap_text("Обед")
    out = s.tap_data("hist:undo")
    assert "Отменить операцию?" in out["text"] and "Обед: −100 CNY" in out["text"]
    confirm = s.find_data("hist:ux")
    assert re.fullmatch(r"hist:ux:[0-9a-f]{12}", confirm)           # в кнопке только одноразовый код
    s.tap_text("◀️ Назад")
    assert "<b>Расход</b>" in s.text()                       # возврат к карточке без отмены
    s.tap_data("hist:undo")
    out = s.tap_data("hist:ux")
    assert "Операция отменена" in out["text"] and "+100 CNY «Наличные CNY»" in out["text"]
    assert balance_of(accounts["Наличные CNY"].id) == 100000
    assert count_tx(tx_type=REVERSAL) == 1

    # исходная запись на месте, помечена как отменённая; повторная отмена недоступна
    s.tap_data("hist:page")
    assert "↩ Обед: −100 CNY" in [text for text, _ in s.buttons()]
    s.tap_text("Обед")
    assert "Статус: <b>отменено</b>" in s.text() and s.find_data("hist:undo") is None
    s.tap_data("hist:page")
    out = s.tap_text("Отмена операции")
    assert "+100 CNY «Наличные CNY»" in out["text"] and "Отменяет операцию" in out["text"]
    assert s.find_data("hist:ux") is None                   # отмену самой отмены предложить нельзя
    s.replay(confirm)                                       # повторное нажатие старой кнопки
    assert "неактуально" in (s.answers()[-1] or "")
    assert count_tx(tx_type=REVERSAL) == 1 and balance_of(accounts["Наличные CNY"].id) == 100000
    with runtime.get_db().read() as conn:
        status = conn.execute("SELECT status FROM transactions WHERE id = ?", (expense_id,)).fetchone()[0]
    assert status == TX_REVERSED


def test_reversal_of_exchange_and_rate_change(app, trip):
    accounts = accounts_of(trip.id)
    s = app.session()
    s.command("exchange")
    s.tap_text("Карта RUB")
    s.tap_text("Наличные CNY")
    s.send("10 000")
    s.tap_data("x:ok")
    s.command("setrate")
    s.send("13,1")
    s.tap_data("rate:ok")
    assert (balance_of(accounts["Карта RUB"].id), balance_of(accounts["Наличные CNY"].id)) == (3000000, 178125)

    s.command("history")
    s.tap_text("Обмен:")
    s.tap_data("hist:undo")
    out = s.tap_data("hist:ux")
    assert "Отмена операции: +10 000 RUB «Карта RUB», −781,25 CNY «Наличные CNY»" in out["text"]
    assert (balance_of(accounts["Карта RUB"].id), balance_of(accounts["Наличные CNY"].id)) == (4000000, 100000)

    s.tap_data("hist:page")
    s.tap_text("Курс:")
    s.tap_data("hist:undo")
    out = s.tap_data("hist:ux")
    assert "Отмена изменения курса: 13,1 → 12,8 RUB за 1 CNY" in out["text"]
    with runtime.get_db().read() as conn:
        trip_now = ws.require_trip(conn, ws.get_or_create_user(conn, ALICE, None).id, trip.id)
    assert trip_now.accounting_rate == Decimal("12.8")


# --- Сценарии 18 и 19: несколько путешествий и переключение ------------------------ #
def test_scenarios_18_19_several_trips_and_switching(app, trip):
    germany = seed_trip(name="Германия", destination="EUR", rate="110",
                        accounts=((CASH, "Наличные EUR", "EUR", 50000),))
    s = app.session()
    out = s.command("switch")
    labels = [text for text, _ in s.buttons()]
    # список по ТЗ §11: название, страна назначения, валютная пара, общий остаток, статус
    assert "✅ <b>Германия</b> — Германия · RUB → EUR · 55 000 RUB · текущее" in out["text"]
    assert "• <b>Китай</b> — Китай · RUB → CNY · 90 000 RUB · активное" in out["text"]
    assert labels == ["✅ Германия", "• Китай", "➕ Создать путешествие", "◀️ В меню"]
    assert s.find_data("menu:newtrip") is not None

    s.tap_text("Китай")
    out_text = s.text()
    assert "🧳 <b>Китай</b>" in out_text and "Курс: 1 CNY = 12,8 RUB" in out_text and "Операций: 0" in out_text
    s.tap_text("Сделать текущим")
    assert "Мой кошелёк — Китай" in s.text()

    # расход и история относятся к текущему путешествию
    spend(s, "100", comment="Обед")
    out = s.command("history")
    assert "История — Китай" in out["text"] and "Операций: 1" in out["text"]
    assert count_tx(trip_id=germany.id) == 0

    # история конкретного путешествия открывается из его карточки
    s.command("switch")
    s.tap_text("Германия")
    s.tap_text("История операций")
    assert "История — Германия" in s.text() and "Операций: 0" in s.text()


def test_trip_rename_finish_resume(app, trip):
    s = app.session()
    s.command("switch")
    s.tap_text("Китай")
    s.tap_text("Переименовать")
    assert "новое название" in s.text()
    out = s.send("Пекин")
    assert "🧳 <b>Пекин</b> · ✅ текущее" in out["text"]

    out = s.tap_text("Завершить путешествие")
    assert "Завершить путешествие «Пекин»?" in out["text"]
    out = s.tap_text("Да, завершить")
    assert "завершено. его можно возобновить" in out["text"].lower()
    with runtime.get_db().read() as conn:
        assert ws.active_trip(conn, ws.get_or_create_user(conn, ALICE, None)) is None
    out = s.send("100")                                    # завершённое путешествие не принимает расходы
    assert "нет активного путешествия" in out["text"].lower() and count_tx(tx_type=EXPENSE) == 0

    out = s.tap_data("menu:trips")
    assert "🏁 <b>Пекин</b> — Китай · RUB → CNY · 90 000 RUB · завершено" in out["text"]
    assert "◀️ В меню" in [text for text, _ in s.buttons()]  # из списка всегда можно вернуться в меню
    s.tap_text("Пекин")
    out = s.tap_text("Возобновить")
    assert "Мой кошелёк — Пекин" in out["text"]
    s.send("100")
    s.tap_text("Наличные CNY")
    s.tap_data("exp:ok")
    assert count_tx(tx_type=EXPENSE) == 1


def test_trip_deletion_requires_confirmation_and_removes_everything(app, trip):
    s = app.session()
    spend(s, "100")
    s.command("switch")
    s.tap_text("Китай")
    out = s.tap_text("Удалить путешествие")
    assert "Удалить путешествие «Китай»?" in out["text"] and "Отменить удаление будет нельзя" in out["text"]
    s.tap_text("◀️ Назад")                                 # отказ — ничего не удалено
    assert count_tx() == 1
    s.tap_text("Удалить путешествие")
    out = s.tap_text("Да, удалить")
    assert "удалено вместе со счетами и историей" in out["text"]
    with runtime.get_db().read() as conn:
        for table in ("trips", "accounts", "transactions", "ledger_entries", "exchange_rates"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    assert s.find_data("menu:newtrip") is not None         # вернулись в меню без путешествия


# --- Настройки и прочие экраны ------------------------------------------------------ #
def test_settings_timezone_change(app, trip):
    s = app.session()
    s.command("start")
    out = s.tap_data("menu:settings")
    assert "Часовой пояс: <b>UTC</b>" in out["text"]
    out = s.tap_data("set:tz")
    assert "Часовой пояс" in out["text"] and s.find_data("set:tzz:480") is not None
    out = s.tap_data("set:tzz:480")
    assert "Часовой пояс: <b>UTC+8</b>" in out["text"]
    with runtime.get_db().read() as conn:
        assert ws.get_or_create_user(conn, ALICE, None).utc_offset_minutes == 480
    assert "Мой кошелёк — Китай" in s.home()["text"]


def test_help_unknown_command_and_non_text(app, trip):
    s = app.session()
    out = s.command("help")
    assert "Справка" in out["text"] and "/setrate" in out["text"]
    out = s.command("foo")
    assert "Не знаю команду /foo" in out["text"]
    s.tap_data("menu")
    out = s.send_sticker()
    assert "Я понимаю текст" in out["text"]


def test_bot_refuses_group_chats(app, trip):
    out = app.driver.group_message("supergroup", "/start")
    assert "только в личных сообщениях" in out["text"]
    assert count_tx() == 0


# --- Первый запуск и возврат из шагов ---------------------------------------------------------- #
def test_scenario_1_first_start_offers_to_create_trip(app):
    """Сценарий 1 ТЗ: при первом запуске нет ни счетов, ни путешествий — бот предлагает создать его."""
    s = app.session()
    out = s.command("start")
    assert "Создать путешествие" in "".join(text for text, _ in out["buttons"])
    assert s.find_data("menu:newtrip") is not None and s.find_data("menu:trips") is None
    out = s.tap_data("menu:newtrip")
    assert "Новое путешествие" in out["text"]


def test_new_account_and_topup_comment_steps_have_way_back(app, trip):
    """Замечание независимой проверки по ТЗ §5: в двух шагах не было кнопок «Назад» и «Отмена»."""
    s = app.session()
    labels = lambda: [text for text, _ in s.buttons()]
    s.command("topup")
    s.tap_data("top:new")
    s.tap_text("Другая валюта")
    assert {"◀️ Назад", "❌ Отмена"} <= set(labels())
    s.tap_text("◀️ Назад")
    assert "Выберите валюту счёта" in s.text()
    s.tap_text("CNY")
    assert {"💵 Наличные", "◀️ Назад", "❌ Отмена"} <= set(labels())
    s.tap_text("◀️ Назад")
    assert "Выберите валюту счёта" in s.text()
    s.tap_text("CNY")
    s.tap_text("💳 Банковская карта")
    s.send("Карта на поездку")
    s.send("500")
    s.tap_text("Комментарий")
    assert {"⏭ Без комментария", "❌ Отмена"} <= set(labels())
    out = s.tap_text("❌ Отмена")
    assert "Мой кошелёк — Китай" in out["text"] and count_tx() == 0


def test_trips_list_has_way_to_menu_without_current_trip(app, trip):
    s = app.session()
    with runtime.get_db().transaction() as conn:
        ws.finish_trip(conn, ws.get_or_create_user(conn, ALICE, None), trip)
    out = s.command("switch")
    assert "🏁 <b>Китай</b> — Китай · RUB → CNY · 90 000 RUB · завершено" in out["text"]
    out = s.tap_text("В меню")
    assert "Создать путешествие" in "".join(text for text, _ in out["buttons"])


def test_transfer_without_same_currency_account_explains_exchange(app, trip):
    """Замечание независимой проверки по ТЗ §9: без счёта в той же валюте перевод невозможен —
    бот объясняет, что нужен обмен."""
    with runtime.get_db().transaction() as conn:
        current = ws.require_trip(conn, ws.get_or_create_user(conn, ALICE, None).id, trip.id)
        ws.create_account(conn, current.id, name="Наличные USD", account_type=CASH, currency="USD",
                          initial_balance=10000)
    s = app.session()
    s.command("transfer")
    s.tap_text("Наличные USD")
    out = s.text()
    assert "Счёт в другой валюте не подойдёт" in out and "«Обмен валюты»" in out
    assert count_tx() == 0


# --- Экранирование пользовательского текста ----------------------------------------------------- #
class _TagCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        self.tags.append(tag)


def assert_only_own_markup(text: str) -> None:
    """В сообщении встречаются только теги разметки самого бота — пользовательский текст экранирован."""
    collector = _TagCollector()
    collector.feed(text)
    assert set(collector.tags) <= {"b", "code"}, collector.tags


def test_special_characters_in_comment_and_account_name_are_escaped(app, trip):
    """Комментарий и название счёта вводит пользователь: без экранирования знаки <, > и &
    либо ломали бы разметку Telegram, либо выводились бы как её часть."""
    s = app.session()
    spend(s, "100", comment="Цена < 5 & ещё <b>жирно</b> и <i>курсив</i>")
    s.command("topup")
    s.tap_data("top:new")
    s.tap_text("CNY")
    s.tap_text("📦 Другое")
    s.send("Заначка <x> & Co")
    s.send("10")
    s.tap_data("top:ok")
    for command in ("start", "wallet", "expenses", "history"):
        assert_only_own_markup(s.command(command)["text"])
    s.tap_text("Цена")
    assert_only_own_markup(s.text())
    assert "Комментарий: Цена &lt; 5 &amp; ещё &lt;b&gt;жирно&lt;/b&gt; и &lt;i&gt;курсив&lt;/i&gt;" in s.text()
    s.command("wallet")
    assert "Заначка &lt;x&gt; &amp; Co" in s.text()
