"""Стенд тестов обработчиков: настоящий роутер TeleBot, записывающий фейковый бот и подставной API курсов.

Сообщения и нажатия кнопок подаются через ``TeleBot.process_new_updates`` —
то есть проверяется настоящая регистрация и маршрутизация обработчиков.
Отправка в Telegram и запросы курсов заменены заглушками: сеть не нужна.
"""

from __future__ import annotations

import itertools
from datetime import datetime, timezone
from decimal import Decimal

import telebot
from telebot import types

import current_api
import runtime
from models import CASH, CARD, Account, Trip
from api_client import RATE_PROBE_AMOUNT
from database import Database
from handlers import navigation

FAKE_TOKEN = "123456789:TEST-TOKEN-NOT-USED-FOR-NETWORK"
ALICE = 101
BOB = 202

#: Известные подставному API курсы к рублю (1 единица валюты = RUB).
RUB_RATES = {
    "CNY": Decimal("12.8"),
    "USD": Decimal("95"),
    "EUR": Decimal("110"),
    "TRY": Decimal("2.6"),
    "JPY": Decimal("0.55"),
    "IDR": Decimal("0.0047"),
}


class FakeApi:
    """Подставной клиент курсов: считает по таблице и умеет «ломаться»."""

    def __init__(self) -> None:
        self.calls: list[tuple[Decimal, str, str]] = []
        self.failure: Exception | None = None

    def _rate(self, from_currency: str, to_currency: str) -> Decimal:
        if from_currency == to_currency:
            return Decimal(1)
        if from_currency in RUB_RATES and to_currency in RUB_RATES:
            return RUB_RATES[from_currency] / RUB_RATES[to_currency]
        if from_currency in RUB_RATES and to_currency == "RUB":
            return RUB_RATES[from_currency]
        if from_currency == "RUB" and to_currency in RUB_RATES:
            return Decimal(1) / RUB_RATES[to_currency]
        raise current_api.CurrencyNotSupportedError("Валюта не поддерживается.", currency=to_currency)

    def convert(self, amount: Decimal, from_currency: str, to_currency: str) -> current_api.ConversionResult:
        self.calls.append((Decimal(amount), from_currency, to_currency))
        if self.failure is not None:
            raise self.failure
        rate = self._rate(from_currency, to_currency)
        converted = (Decimal(amount) * rate).quantize(Decimal("0.000001"))
        return current_api.ConversionResult(
            original_amount=Decimal(amount),
            from_currency=from_currency,
            converted_amount=converted,
            to_currency=to_currency,
            rate=rate,
            timestamp=1,
            retrieved_at=datetime.now(timezone.utc),
            source="fake",
        )

    def rate(self, from_currency: str, to_currency: str) -> Decimal:
        result = self.convert(RATE_PROBE_AMOUNT, from_currency, to_currency)
        return result.converted_amount / RATE_PROBE_AMOUNT


def readable(text: str) -> str:
    """Неразрывные пробелы-разделители разрядов заменяются обычными — так ожидания в тестах читаются легче."""
    return text.replace(" ", " ")


def _buttons(keyboard) -> list[tuple[str, str]]:
    if keyboard is None:
        return []
    return [(readable(button.text), button.callback_data) for row in keyboard.keyboard for button in row]


class Recorder:
    """Записывает всё, что бот «отправляет» в Telegram, вместо реальной отправки."""

    def __init__(self) -> None:
        self.out: list[dict] = []
        self.answers: list[str | None] = []
        self.deleted: list[int] = []
        self._message_ids = itertools.count(500)

    def send_message(self, chat_id, text, reply_markup=None, parse_mode=None, **kwargs):
        entry = {
            "kind": "send", "chat_id": chat_id, "message_id": next(self._message_ids),
            "text": readable(text), "buttons": _buttons(reply_markup),
        }
        self.out.append(entry)
        chat = types.Chat(chat_id, "private")
        return types.Message(entry["message_id"], None, 0, chat, "text", {"text": text}, "{}")

    def edit_message_text(self, text, chat_id=None, message_id=None, inline_message_id=None,
                          reply_markup=None, parse_mode=None, **kwargs):
        self.out.append({
            "kind": "edit", "chat_id": chat_id, "message_id": message_id,
            "text": readable(text), "buttons": _buttons(reply_markup),
        })
        return True

    def answer_callback_query(self, callback_query_id, text=None, show_alert=False, **kwargs):
        self.answers.append(readable(text) if text else text)

    def delete_message(self, chat_id, message_id, **kwargs):
        self.deleted.append(message_id)
        return True


class Driver:
    """Экземпляр бота с записывающими заглушками вместо Telegram."""

    def __init__(self) -> None:
        self.rec = Recorder()
        self.bot = telebot.TeleBot(FAKE_TOKEN, parse_mode="HTML", threaded=False, validate_token=False)
        navigation.register(self.bot)
        self.bot.send_message = self.rec.send_message
        self.bot.edit_message_text = self.rec.edit_message_text
        self.bot.answer_callback_query = self.rec.answer_callback_query
        self.bot.delete_message = self.rec.delete_message
        self._update_ids = itertools.count(1)
        self._callback_ids = itertools.count(1)

    def session(self, telegram_id: int) -> "Session":
        return Session(self, telegram_id)

    def group_message(self, chat_type: str, text: str, telegram_id: int = 303) -> dict | None:
        chat = types.Chat(-1001234567890, chat_type)
        user = types.User(telegram_id, False, "Тест")
        message = types.Message(10, user, 0, chat, "text", {"text": text}, "{}")
        self.bot.process_new_updates([types.Update(update_id=next(self._update_ids), message=message)])
        return self.rec.out[-1] if self.rec.out else None


class Session:
    """Пользователь, который пишет боту и нажимает кнопки."""

    def __init__(self, driver: Driver, telegram_id: int) -> None:
        self.driver = driver
        self.telegram_id = telegram_id
        self.user = types.User(telegram_id, False, "Тест", f"user{telegram_id}")
        self.chat = types.Chat(telegram_id, "private")
        self._message_ids = itertools.count(1000 + telegram_id * 1000)

    # --- ввод -------------------------------------------------------------- #
    def send(self, text: str) -> dict:
        message = types.Message(
            next(self._message_ids), self.user, 0, self.chat, "text", {"text": text}, "{}"
        )
        return self._process(types.Update(update_id=next(self.driver._update_ids), message=message))

    def send_sticker(self) -> dict:
        message = types.Message(next(self._message_ids), self.user, 0, self.chat, "sticker", {}, "{}")
        return self._process(types.Update(update_id=next(self.driver._update_ids), message=message))

    def command(self, name: str) -> dict:
        return self.send("/" + name)

    def home(self) -> dict:
        """Нажатие кнопки «В меню» (точные данные ``menu``)."""
        return self.replay("menu")

    def tap_data(self, prefix: str) -> dict:
        data = self.find_data(prefix)
        assert data is not None, f"Кнопка с данными «{prefix}…» не найдена. Экран:\n{self.text()}\nКнопки: {self.datas()}"
        return self.replay(data)

    def tap_text(self, fragment: str) -> dict:
        data = self.find_text(fragment)
        assert data is not None, f"Кнопка с текстом «{fragment}» не найдена. Экран:\n{self.text()}\nКнопки: {self.buttons()}"
        return self.replay(data)

    def replay(self, data: str) -> dict:
        """Нажатие кнопки с точными данными (в том числе повторное нажатие старой кнопки)."""
        message = types.Message(7_777, None, 0, self.chat, "text", {}, "{}")
        call = types.CallbackQuery(
            id=str(next(self.driver._callback_ids)), from_user=self.user, chat_instance="ci", json_string="{}",
            data=data, message=message,
        )
        return self._process(types.Update(update_id=next(self.driver._update_ids), callback_query=call))

    def _process(self, update: types.Update) -> dict:
        """Прокручивает обновление через бота и возвращает последний ответ этому пользователю.

        Ответы разных пользователей лежат в общем журнале, поэтому фильтруются по чату;
        если бот ответил только всплывающим уведомлением (``answers()``), возвращается пустой экран.
        """
        self.driver.bot.process_new_updates([update])
        mine = [entry for entry in self.driver.rec.out if entry["chat_id"] == self.telegram_id]
        if mine:
            return mine[-1]
        return {"kind": "answer", "chat_id": self.telegram_id, "message_id": None, "text": "", "buttons": []}

    # --- чтение ответов ----------------------------------------------------- #
    def last(self) -> dict:
        mine = [entry for entry in self.driver.rec.out if entry["chat_id"] == self.telegram_id]
        assert mine, "Бот ещё ничего не отвечал этому пользователю"
        return mine[-1]

    def text(self) -> str:
        return self.last()["text"]

    def buttons(self) -> list[tuple[str, str]]:
        return self.last()["buttons"]

    def datas(self) -> list[str]:
        return [data for _, data in self.buttons()]

    def find_data(self, prefix: str) -> str | None:
        return next((data for _, data in self.buttons() if data.startswith(prefix)), None)

    def find_text(self, fragment: str) -> str | None:
        return next((data for text, data in self.buttons() if fragment in text), None)

    def answers(self) -> list[str | None]:
        return self.driver.rec.answers


class App:
    """База данных, подставной API и экземпляр бота; ``restart`` имитирует перезапуск процесса."""

    def __init__(self, path: str = ":memory:") -> None:
        self.db = Database(path)
        self.db.initialize()
        self.api = FakeApi()
        runtime.configure(self.db, self.api)
        self.driver = Driver()

    def session(self, telegram_id: int = ALICE) -> Session:
        return self.driver.session(telegram_id)

    def restart(self) -> None:
        """Новый процесс: свежий экземпляр бота без какой-либо памяти, та же база данных."""
        runtime.configure(self.db, self.api)
        self.driver = Driver()

    def close(self) -> None:
        self.db.close()


# --- Подготовка данных напрямую через сервисы -------------------------------- #
DEFAULT_ACCOUNTS = (
    (CASH, "Наличные CNY", "CNY", 100000),      # 1 000 CNY
    (CARD, "Карта CNY", "CNY", 290625),         # 2 906,25 CNY
    (CARD, "Карта RUB", "RUB", 4000000),        # 40 000 RUB
)


def seed_trip(
    *,
    telegram_id: int = ALICE,
    name: str = "Китай",
    home: str = "RUB",
    destination: str = "CNY",
    rate: str = "12.8",
    accounts: tuple = DEFAULT_ACCOUNTS,
) -> Trip:
    """Создаёт путешествие с наличными счетами напрямую в базе — для тестов, не связанных с созданием."""
    import wallet_service as ws
    from wallet_service import NewAccount

    with runtime.get_db().transaction() as conn:
        user = ws.get_or_create_user(conn, telegram_id, f"user{telegram_id}")
        return ws.create_trip(
            conn, user, name=name, departure_country="Россия", destination_country=name,
            home_currency=home, destination_currency=destination, accounting_rate=Decimal(rate),
            rate_source="api",
            accounts=[NewAccount(name, kind, currency, balance) for kind, name, currency, balance in accounts],
        )


def accounts_of(trip_id: int) -> dict[str, Account]:
    import wallet_service as ws

    with runtime.get_db().read() as conn:
        return {account.name: account for account in ws.list_accounts(conn, trip_id)}


def balance_of(account_id: int) -> int:
    import wallet_service as ws

    with runtime.get_db().read() as conn:
        return ws.account_balance(conn, account_id)


def count_tx(*, tx_type: str | None = None, trip_id: int | None = None) -> int:
    with runtime.get_db().read() as conn:
        sql, params = "SELECT COUNT(*) FROM transactions WHERE 1 = 1", []
        if tx_type:
            sql += " AND transaction_type = ?"
            params.append(tx_type)
        if trip_id:
            sql += " AND trip_id = ?"
            params.append(trip_id)
        return conn.execute(sql, params).fetchone()[0]
