"""Конфигурация Travel Wallet.

Все настройки читаются из переменных окружения; файл ``.env`` рядом с проектом
подгружается через python-dotenv (переменные окружения имеют приоритет).

Секреты — ``TELEGRAM_BOT_TOKEN`` и ``EXCHANGERATE_API_KEY`` — в логи, сообщения
и исключения не попадают: модуль сообщает о них только сам факт их наличия.
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "wallet.db"
LOG_PATH = DATA_DIR / "bot.log"

BOT_TOKEN_ENV_VAR = "TELEGRAM_BOT_TOKEN"
API_KEY_ENV_VAR = "EXCHANGERATE_API_KEY"

load_dotenv(ENV_PATH, override=False)


def bot_token() -> str:
    """Токен Telegram-бота; пустая строка, если он не задан."""
    return os.environ.get(BOT_TOKEN_ENV_VAR, "").strip()


def api_key() -> str:
    """Ключ exchangerate.host; пустая строка, если он не задан."""
    return os.environ.get(API_KEY_ENV_VAR, "").strip()


def missing_settings() -> list[str]:
    """Возвращает список проблем конфигурации — без значений секретов."""
    problems: list[str] = []
    if not api_key():
        problems.append(
            f"Не задан API-ключ exchangerate.host: добавьте в {ENV_PATH.name} строку {API_KEY_ENV_VAR}=..."
        )
    if not bot_token():
        problems.append(
            f"Не задан токен Telegram-бота: добавьте в {ENV_PATH.name} строку {BOT_TOKEN_ENV_VAR}=..."
        )
    return problems
