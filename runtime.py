"""Общие объекты приложения — база данных и клиент курсов — для обработчиков.

Тесты и ``bot.py`` настраивают их через :func:`configure`; обработчики не
создают подключений и не читают ``.env`` самостоятельно.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from api_client import RateApi
    from database import Database


class _Runtime:
    db: "Database | None" = None
    api: "RateApi | None" = None
    #: Идентификатор текущего запуска бота: отметка «идёт запрос к сервису» из прошлого запуска устаревает.
    instance: str = ""


runtime = _Runtime()


def configure(db: "Database", api: "RateApi") -> None:
    runtime.db = db
    runtime.api = api
    runtime.instance = uuid.uuid4().hex


def instance_id() -> str:
    """Идентификатор запуска бота; меняется при каждом запуске процесса."""
    return runtime.instance


def get_db() -> "Database":
    if runtime.db is None:
        raise RuntimeError("База данных не настроена: вызовите runtime.configure().")
    return runtime.db


def get_api() -> "RateApi":
    if runtime.api is None:
        raise RuntimeError("Клиент курсов не настроен: вызовите runtime.configure().")
    return runtime.api
