"""Запуск Telegram-бота Travel Wallet.

    python bot.py

Перед запуском проверяет конфигурацию (``.env``), создаёт базу данных и
подключает обработчики. Токен бота и API-ключ не попадают в журнал: записи
журнала, включая трассировки исключений, пропускаются через форматер,
затирающий секреты.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

import telebot

import config
import runtime
from api_client import RateApi
from database import Database
from handlers import navigation

logger = logging.getLogger(__name__)


class RedactingFormatter(logging.Formatter):
    """Форматер журнала, затирающий секреты в готовой записи.

    Затирание выполняется после форматирования, вместе с трассировкой: исключения
    сетевой библиотеки содержат адрес запроса, а в нём — токен бота.
    """

    def __init__(self, fmt: str | None = None, datefmt: str | None = None,
                 secrets: tuple[str, ...] = ()) -> None:
        super().__init__(fmt, datefmt)
        self._secrets = [secret for secret in secrets if secret]

    def format(self, record: logging.LogRecord) -> str:
        text = super().format(record)
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text


def setup_logging() -> None:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    formatter = RedactingFormatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s",
        secrets=(config.bot_token(), config.api_key()),
    )
    console = logging.StreamHandler()
    console.setFormatter(formatter)
    file_handler = RotatingFileHandler(
        config.LOG_PATH, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    logging.basicConfig(level=logging.INFO, handlers=[console, file_handler])
    # pyTelegramBotAPI при импорте ставит собственный обработчик в консоль — без затирания
    # секретов и с дублированием. Убираем его: сообщения библиотеки идут только через наши.
    library_logger = logging.getLogger("TeleBot")
    for handler in library_logger.handlers[:]:
        library_logger.removeHandler(handler)
    for noisy in ("urllib3", "telebot.apihelper"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def create_bot(token: str) -> telebot.TeleBot:
    """Создаёт бота с зарегистрированными обработчиками (токен передаётся явно — удобно для тестов)."""
    bot = telebot.TeleBot(token, parse_mode="HTML", threaded=True)
    navigation.register(bot)
    return bot


def main() -> None:
    setup_logging()
    problems = config.missing_settings()
    if problems:
        print("Запуск невозможен:", file=sys.stderr)
        for problem in problems:
            print(f"  • {problem}", file=sys.stderr)
        sys.exit(1)
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    database = Database(config.DB_PATH)
    database.initialize()
    runtime.configure(database, RateApi())

    bot = create_bot(config.bot_token())
    try:
        me = bot.get_me()
        logger.info("Travel Wallet запущен: @%s", me.username)
    except Exception as exc:
        logger.error("Telegram не принял токен бота (%s).", type(exc).__name__)
        print("Telegram не принял токен: проверьте TELEGRAM_BOT_TOKEN в .env.", file=sys.stderr)
        sys.exit(1)
    logger.info("База данных: %s", config.DB_PATH)
    bot.infinity_polling(timeout=30, long_polling_timeout=20, skip_pending=False)


if __name__ == "__main__":
    main()
