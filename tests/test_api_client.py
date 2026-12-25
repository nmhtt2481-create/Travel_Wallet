"""Тесты клиента курсов: троттлинг, кэш и сообщения об ошибках.

``current_api.convert_currency`` замокан — реальных запросов к exchangerate.host нет,
квота не расходуется.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import api_client
import current_api
from api_client import RateApi, describe_api_error, retry_allowed


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def conversion(amount: str, rate: str, result: str, src: str = "RUB", dst: str = "CNY") -> current_api.ConversionResult:
    from datetime import datetime, timezone

    return current_api.ConversionResult(
        original_amount=Decimal(amount),
        from_currency=src,
        converted_amount=Decimal(result),
        to_currency=dst,
        rate=Decimal(rate),
        timestamp=1,
        retrieved_at=datetime.now(timezone.utc),
        source=current_api.CONVERT_URL,
    )


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def api(clock, monkeypatch):
    calls: list[tuple[Decimal, str, str]] = []

    def fake_convert(amount, from_currency, to_currency):
        calls.append((Decimal(amount), from_currency, to_currency))
        return conversion(format(amount, "f"), "0.078125", format(Decimal(amount) * Decimal("0.078125"), "f"))

    monkeypatch.setattr(current_api, "convert_currency", fake_convert)
    client = RateApi(min_interval_seconds=1.1, cache_ttl_seconds=900, error_ttl_seconds=60, clock=clock, sleep=clock.sleep)
    client.calls = calls
    return client


def test_identical_requests_are_served_from_cache(api):
    first = api.convert(Decimal("10000"), "RUB", "CNY")
    second = api.convert(Decimal("10000"), "rub", "cny")
    assert first is second
    assert len(api.calls) == 1


def test_different_requests_are_throttled(api, clock):
    api.convert(Decimal("10000"), "RUB", "CNY")
    clock.now = 0.5  # полсекунды спустя
    api.convert(Decimal("20000"), "RUB", "CNY")
    assert len(api.calls) == 2
    assert clock.sleeps == [pytest.approx(0.6)]


def test_no_sleep_when_enough_time_passed(api, clock):
    api.convert(Decimal("10000"), "RUB", "CNY")
    clock.now = 5.0
    api.convert(Decimal("20000"), "RUB", "CNY")
    assert clock.sleeps == []


def test_rate_uses_probe_amount_and_precise_result(api):
    rate = api.rate("CNY", "RUB")
    assert api.calls == [(api_client.RATE_PROBE_AMOUNT, "CNY", "RUB")]
    # ответ на 1000 единиц: result / 1000 — без потери точности
    assert rate == Decimal("1000") * Decimal("0.078125") / Decimal(1000)


def test_rate_from_conversion_result():
    """Курс «1 RUB = ? CNY» из конвертации 100 000 RUB → 7 812,50 CNY."""
    result = conversion("100000", "0.078125", "7812.50")
    assert RateApi.rate_from(result) == Decimal("0.078125")
    back = conversion("10000", "12.8", "128000", src="CNY", dst="RUB")
    assert RateApi.rate_from(back) == Decimal("12.8")


def test_errors_are_cached_for_a_short_time(api, clock, monkeypatch):
    def failing(amount, from_currency, to_currency):
        raise current_api.NetworkError("недоступен")

    monkeypatch.setattr(current_api, "convert_currency", failing)
    with pytest.raises(current_api.NetworkError):
        api.convert(Decimal(1), "RUB", "CNY")
    clock.now = 10.0
    with pytest.raises(current_api.NetworkError):
        api.convert(Decimal(1), "RUB", "CNY")
    clock.now = 70.0  # срок кэша ошибок истёк — запрос повторяется
    with pytest.raises(current_api.NetworkError):
        api.convert(Decimal(1), "RUB", "CNY")


def test_clear_cache(api):
    api.convert(Decimal("10000"), "RUB", "CNY")
    api.clear_cache()
    clock_now = api._clock()
    api._last_request = clock_now - 5
    api.convert(Decimal("10000"), "RUB", "CNY")
    assert len(api.calls) == 2


def test_cache_is_bounded(api, clock):
    for index in range(api_client.MAX_CACHE_ENTRIES + 10):
        api._last_request = None
        api.convert(Decimal(index + 1), "RUB", "CNY")
    assert len(api._cache) == api_client.MAX_CACHE_ENTRIES


@pytest.mark.parametrize(
    ("exc", "fragment"),
    [
        (current_api.MissingAPIKeyError("ключ не задан"), "не настроен API-ключ"),
        (current_api.AuthenticationError("bad key"), "отклонил API-ключ"),
        (current_api.PlanRestrictedError("plan"), "не включает конвертацию"),
        (current_api.RateLimitError("429"), "лимит запросов"),
        (current_api.CurrencyNotSupportedError("x", currency="XXX"), "XXX"),
        (current_api.NetworkError("down"), "недоступен"),
        (current_api.APITimeoutError("timeout"), "недоступен"),
        (current_api.InvalidAmountError("amount"), "сумма"),
        (current_api.APIError("other"), "ошибку"),
    ],
)
def test_describe_api_error_is_friendly(exc, fragment):
    text = describe_api_error(exc)
    assert fragment in text
    assert "access_key" not in text


def test_retry_offered_only_for_transient_errors():
    assert retry_allowed(current_api.NetworkError("down"))
    assert retry_allowed(current_api.RateLimitError("429"))
    assert not retry_allowed(current_api.MissingAPIKeyError("no key"))
    assert not retry_allowed(current_api.AuthenticationError("bad key"))
