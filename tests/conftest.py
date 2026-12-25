"""Общие приспособления тестов: путь к проекту, база в памяти и демо-кошелёк из примера ТЗ.

Сеть не нужна: реальные HTTP-запросы здесь не выполняются.
"""

from __future__ import annotations

import sys
from decimal import Decimal
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import logging  # noqa: E402

import harness  # noqa: E402
import wallet_service  # noqa: E402
from database import Database  # noqa: E402
from models import CARD, CASH  # noqa: E402
from wallet_service import NewAccount  # noqa: E402

ALICE = 101
BOB = 202


@pytest.fixture
def db():
    """База данных в памяти с созданной схемой."""
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def alice(db):
    with db.transaction() as conn:
        return wallet_service.get_or_create_user(conn, ALICE, "alice")


@pytest.fixture
def bob(db):
    with db.transaction() as conn:
        return wallet_service.get_or_create_user(conn, BOB, "bob")


@pytest.fixture
def trip(db, alice):
    """Китай из примера ТЗ: RUB → CNY по курсу 12,8.

    Наличные CNY — 1 000; карта CNY — 2 906,25; карта RUB — 40 000.
    """
    with db.transaction() as conn:
        return wallet_service.create_trip(
            conn,
            alice,
            name="Китай",
            departure_country="Россия",
            destination_country="Китай",
            home_currency="RUB",
            destination_currency="CNY",
            accounting_rate=Decimal("12.8"),
            rate_source=wallet_service.RATE_API,
            accounts=[
                NewAccount("Наличные CNY", CASH, "CNY", 100000),
                NewAccount("Карта CNY", CARD, "CNY", 290625),
                NewAccount("Карта RUB", CARD, "RUB", 4000000),
            ],
        )


@pytest.fixture
def accounts(db, trip):
    """Счета демо-путешествия по названиям."""
    with db.read() as conn:
        return {account.name: account for account in wallet_service.list_accounts(conn, trip.id)}


@pytest.fixture
def app():
    """Приложение целиком: база в памяти, подставной API и экземпляр бота с записывающей заглушкой."""
    application = harness.App()
    yield application
    application.close()


@pytest.fixture(autouse=True)
def fail_on_internal_errors(request, caplog):
    """В тестах обработчиков любая непойманная ошибка внутри бота проваливает тест."""
    if not request.module.__name__.startswith("test_handlers"):
        yield
        return
    with caplog.at_level(logging.INFO):
        yield
    internal = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert not internal, [f"{record.name}: {record.getMessage()}" for record in internal]
