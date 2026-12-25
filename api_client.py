"""Единственная точка обращения к exchangerate.host: ``current_api`` + троттлинг и кэш.

Free-тариф даёт 100 запросов в месяц и пропускает около одного запроса в
секунду, поэтому клиент никогда не отправляет два запроса подряд чаще лимита
и переиспользует свежие ответы вместо повторных обращений.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from decimal import Decimal
from typing import Any, Callable

import current_api
from current_api import ConversionResult

#: Сумма, которой «щупают» курс: результат на неё даёт курс точнее, чем на 1 единицу,
#: потому что сервер отдаёт результат с фиксированным числом знаков.
RATE_PROBE_AMOUNT = Decimal(1000)

MAX_CACHE_ENTRIES = 256


class RateApi:
    """Обёртка над :func:`current_api.convert_currency` с троттлингом и кэшем ответов."""

    def __init__(
        self,
        *,
        min_interval_seconds: float = 1.1,
        cache_ttl_seconds: float = 900.0,
        error_ttl_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._min_interval = min_interval_seconds
        self._cache_ttl = cache_ttl_seconds
        self._error_ttl = error_ttl_seconds
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._last_request: float | None = None
        self._cache: OrderedDict[tuple[str, str, str], tuple[float, Any, bool]] = OrderedDict()

    def convert(self, amount: Decimal, from_currency: str, to_currency: str) -> ConversionResult:
        """Конвертация суммы; одинаковый запрос в пределах срока кэша не повторяется."""
        key = (format(Decimal(amount), "f"), from_currency.upper(), to_currency.upper())
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None:
                saved_at, value, failed = hit
                ttl = self._error_ttl if failed else self._cache_ttl
                if self._clock() - saved_at < ttl:
                    if failed:
                        raise value
                    return value
            self._throttle()
            try:
                result = current_api.convert_currency(amount, from_currency, to_currency)
            except current_api.APIError as exc:
                self._store(key, exc, failed=True)
                raise
            self._store(key, result, failed=False)
            return result

    def rate(self, from_currency: str, to_currency: str) -> Decimal:
        """Точный курс: сколько единиц ``to_currency`` дают за 1 единицу ``from_currency``."""
        result = self.convert(RATE_PROBE_AMOUNT, from_currency, to_currency)
        return result.converted_amount / RATE_PROBE_AMOUNT

    @staticmethod
    def rate_from(result: ConversionResult) -> Decimal:
        """Точный курс из результата конвертации: ``1 from = rate to``.

        Берётся отношение результата к исходной сумме: сервер вычисляет
        ``result`` точнее, чем округлённое поле ``info.quote``.
        """
        return result.converted_amount / result.original_amount

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    # --- внутреннее -------------------------------------------------------- #
    def _throttle(self) -> None:
        """Не отправляет запрос чаще, чем раз в ``min_interval_seconds``."""
        if self._last_request is not None:
            wait = self._min_interval - (self._clock() - self._last_request)
            if wait > 0:
                self._sleep(wait)
        self._last_request = self._clock()

    def _store(self, key: tuple[str, str, str], value: Any, *, failed: bool) -> None:
        self._cache[key] = (self._clock(), value, failed)
        self._cache.move_to_end(key)
        while len(self._cache) > MAX_CACHE_ENTRIES:
            self._cache.popitem(last=False)


def describe_api_error(exc: Exception) -> str:
    """Переводит ошибку API в понятное пользователю сообщение (без ключей и технических деталей)."""
    if isinstance(exc, current_api.MissingAPIKeyError):
        return "Курс не получен: у бота не настроен API-ключ сервиса курсов."
    if isinstance(exc, current_api.AuthenticationError):
        return "Курс не получен: сервис курсов отклонил API-ключ."
    if isinstance(exc, current_api.PlanRestrictedError):
        return "Курс не получен: тариф сервиса курсов не включает конвертацию."
    if isinstance(exc, current_api.RateLimitError):
        return "Курс не получен: исчерпан лимит запросов к сервису курсов. Повторите позже или введите курс вручную."
    if isinstance(exc, current_api.CurrencyNotSupportedError):
        currency = getattr(exc, "currency", None)
        suffix = f" ({currency})" if currency else ""
        return f"Курс не получен: сервис курсов не поддерживает валюту{suffix}."
    if isinstance(exc, (current_api.NetworkError, current_api.APITimeoutError)):
        return "Сервис курсов сейчас недоступен. Повторите запрос или введите курс вручную."
    if isinstance(exc, current_api.InvalidAmountError):
        return "Курс не получен: сумма для конвертации вне диапазона, который принимает сервис курсов."
    return "Сервис курсов вернул ошибку. Повторите запрос или введите курс вручную."


def retry_allowed(exc: Exception) -> bool:
    """Стоит ли предлагать повторный запрос после такой ошибки."""
    return not isinstance(exc, (current_api.MissingAPIKeyError, current_api.AuthenticationError))
