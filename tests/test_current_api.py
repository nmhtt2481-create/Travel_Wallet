"""Автоматические тесты модуля ``current_api``.

Все HTTP-запросы замоканы: при обычном запуске реальный API не вызывается,
квота не расходуется. Фикстуры ответов — официальная OpenAPI-спецификация
exchangerate.host (endpoint ``/convert``) и реальные ответы сервера от 25.12.2026:
успешная конвертация USD → EUR и ошибки 401 и 429.

Запуск из корня проекта (сеть не нужна, реальный API не вызывается)::

    python -m unittest discover -s tests -v
    python -m pytest tests
"""

from __future__ import annotations

import ast
import dataclasses
import importlib
import inspect
import json
import logging
import os
import subprocess
import sys
import traceback
import unittest
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

import requests

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import current_api  # noqa: E402

API_KEY = "TESTKEY-0123456789-SECRET"

# Официальный пример успешного ответа /convert (OpenAPI 3.1.0, пример «convertExample»).
CONVERT_EXAMPLE = b"""
{
  "success": true,
  "terms": "https://currencylayer.com/terms",
  "privacy": "https://currencylayer.com/privacy",
  "query": {"from": "USD", "to": "EUR", "amount": 10},
  "info": {"timestamp": 1519328414, "quote": 0.813399},
  "result": 8.13399
}
"""
# Реальный успешный ответ сервера на /convert (USD → EUR), тело без изменений.
REAL_CONVERT_SUCCESS = (
    b'{"success":true,"terms":"https:\\/\\/currencylayer.com\\/terms",'
    b'"privacy":"https:\\/\\/currencylayer.com\\/privacy",'
    b'"query":{"from":"USD","to":"EUR","amount":10.5},'
    b'"info":{"timestamp":1798200845,"quote":0.93374},"result":9.804273}'
)
# Реальные ответы сервера на запрос без действующего ключа (HTTP 401).
REAL_INVALID_KEY = (
    b'{"success": false, "error": {"code": 101, "type": "invalid_access_key", '
    b'"info": "You have not supplied a valid API Access Key. [Technical Support: support@apilayer.com]"}}'
)
REAL_MISSING_KEY = (
    b'{"success": false, "error": {"code": 101, "type": "missing_access_key", '
    b'"info": "You have not supplied an API Access Key. [Required format: access_key=YOUR_ACCESS_KEY]"}}'
)
# Примеры ошибок из OpenAPI-спецификации.
PLAN_RESTRICTED = (
    b'{"success": false, "error": {"code": 105, "type": "function_access_restricted", '
    b'"info": "Access Restricted - Your current Subscription Plan does not support this API Function."}}'
)
# Реальный ответ сервера на второй запрос, отправленный сразу за первым (HTTP 429).
REAL_RATE_LIMIT = json.dumps(
    {
        "success": False,
        "error": {
            "code": 106,
            "type": "rate_limit_reached",
            "info": 'You have exceeded the maximum rate limitation allowed on your subscription plan. '
            'Please refer to the "Rate Limits" section of the API Documentation for details.',
        },
    }
).encode("utf-8")
INTERNAL_ERROR = (
    b'{"success": false, "error": {"code": 0, "type": "internal_error", '
    b'"info": "An error has occured. [Technical Support: support@apilayer.com]"}}'
)
NOT_FOUND = (
    b'{"success": false, "error": {"code": 404, "type": "404_not_found", '
    b'"info": "404 - The requested resource could not be found. Please try again or contact support."}}'
)

# Все 249 кодов ISO 3166-1 alpha-2 (снимок базы стандарта на 25.12.2026).
ISO3166_ALPHA2 = """
AD AE AF AG AI AL AM AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI
BJ BL BM BN BO BQ BR BS BT BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN
CO CR CU CV CW CX CY CZ DE DJ DK DM DO DZ EC EE EG EH ER ES ET FI FJ FK
FM FO FR GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK HM
HN HR HT HU ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN
KP KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK
ML MM MN MO MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP
NR NU NZ OM PA PE PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW
SA SB SC SD SE SG SH SI SJ SK SL SM SN SO SR SS ST SV SX SY SZ TC TD TF
TG TH TJ TK TL TM TN TO TR TT TV TW TZ UA UG UM US UY UZ VA VC VE VG VI
VN VU WF WS YE YT ZA ZM ZW
""".split()


def make_response(status_code: int = 200, body: bytes = b"", content_type: str = "application/json"):
    """Настоящий ``requests.Response`` с заданным телом: модуль разбирает его своим кодом."""
    response = requests.Response()
    response.status_code = status_code
    response._content = body
    response.headers["Content-Type"] = content_type
    response.url = "https://api.exchangerate.host/convert"
    response.encoding = "utf-8"
    return response


def success_body(quote, result, *, from_="USD", to="EUR", amount=10, timestamp=1519328414):
    """Тело успешного ответа в документированном формате; ``quote`` и ``result`` — как есть."""
    return (
        '{"success": true, "terms": "https://currencylayer.com/terms",'
        ' "privacy": "https://currencylayer.com/privacy",'
        f' "query": {{"from": "{from_}", "to": "{to}", "amount": {amount}}},'
        f' "info": {{"timestamp": {timestamp}, "quote": {quote}}},'
        f" \"result\": {result}}}"
    ).encode("utf-8")


def error_body(code, error_type, info=""):
    return (
        f'{{"success": false, "error": {{"code": {code}, "type": "{error_type}", "info": "{info}"}}}}'
    ).encode("utf-8")


def request_params(http_get: mock.Mock) -> dict[str, str]:
    """Параметры последнего HTTP-запроса."""
    return http_get.call_args.kwargs["params"]


class ApiTestCase(unittest.TestCase):
    """Общая обвязка: ключ задан, реальные HTTP-запросы запрещены."""

    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {current_api.API_KEY_ENV_VAR: API_KEY}))
        self.enterContext(mock.patch.object(current_api, "RETRY_BACKOFF_SECONDS", 0))
        self.enterContext(
            mock.patch(
                "requests.sessions.Session.send",
                side_effect=AssertionError("Реальная отправка HTTP-запроса запрещена в тестах"),
            )
        )
        patcher = mock.patch(
            "current_api.requests.get",
            side_effect=AssertionError("HTTP-запрос не замокан в тесте"),
        )
        self.http_get = self.enterContext(patcher)
        # Сообщения логгера модуля не должны засорять вывод тестов;
        # assertLogs в тестах ставит свой обработчик и от этого не зависит.
        root = logging.getLogger()
        quiet = logging.NullHandler()
        root.addHandler(quiet)
        self.addCleanup(root.removeHandler, quiet)

    def respond(self, *outcomes):
        """Задаёт последовательность ответов (или исключений) на последовательные запросы.

        Запросов больше, чем исходов, считается ошибкой теста (StopIteration).
        """
        self.http_get.side_effect = list(outcomes)
        self.http_get.return_value = None

    def always(self, outcome):
        """Один и тот же ответ (или исключение) на любую попытку запроса."""
        if isinstance(outcome, Exception):
            self.http_get.side_effect = outcome
        else:
            self.http_get.side_effect = None
            self.http_get.return_value = outcome


class GetExchangeRateTests(ApiTestCase):
    """Сценарий 1: получение корректного курса."""

    def test_parses_documented_response(self):
        self.respond(make_response(200, CONVERT_EXAMPLE))

        rate = current_api.get_exchange_rate("usd", "EUR")

        self.assertIsInstance(rate, current_api.ExchangeRate)
        self.assertEqual((rate.from_currency, rate.to_currency), ("USD", "EUR"))
        self.assertIsInstance(rate.rate, Decimal)
        self.assertEqual(rate.rate, Decimal("0.813399"))
        self.assertEqual(rate.timestamp, 1519328414)
        self.assertEqual(rate.source, "https://api.exchangerate.host/convert")
        self.assertEqual(rate.retrieved_at.utcoffset(), timedelta(0))

    def test_request_targets_only_convert_over_https(self):
        self.respond(make_response(200, CONVERT_EXAMPLE))

        current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(self.http_get.call_count, 1)
        call = self.http_get.call_args
        self.assertEqual(call.args, ("https://api.exchangerate.host/convert",))
        # Ровно четыре обязательных параметра из документации — и никаких других.
        self.assertEqual(
            call.kwargs["params"],
            {"access_key": API_KEY, "from": "USD", "to": "EUR", "amount": "1"},
        )
        self.assertEqual(call.kwargs["timeout"], current_api.REQUEST_TIMEOUT)

    def test_rate_is_decimal_not_float(self):
        self.respond(make_response(200, success_body("0.1", "0.1")))

        rate = current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(str(rate.rate), "0.1")
        # Во float здесь получилось бы 0.30000000000000004.
        self.assertEqual(rate.rate * 3, Decimal("0.3"))

    def test_parses_real_server_response(self):
        self.respond(make_response(200, REAL_CONVERT_SUCCESS))

        rate = current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(rate.rate, Decimal("0.93374"))
        self.assertEqual(rate.timestamp, 1798200845)

    def test_timestamp_is_none_when_api_omits_it(self):
        self.respond(make_response(200, b'{"success": true, "info": {"quote": 2.5}, "result": 2.5}'))

        rate = current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(rate.timestamp, None)
        self.assertEqual(rate.rate, Decimal("2.5"))

    def test_rate_is_derived_from_result_when_quote_is_missing(self):
        self.respond(make_response(200, b'{"success": true, "result": 0.75}'))

        rate = current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(rate.rate, Decimal("0.75"))

    def test_non_positive_rate_is_rejected(self):
        for quote in ("0", "-1.5", "NaN"):
            with self.subTest(quote=quote):
                self.respond(make_response(200, success_body(quote, "5")))
                with self.assertRaises(current_api.APIError) as caught:
                    current_api.get_exchange_rate("USD", "EUR")
                self.assertNotIsInstance(caught.exception, current_api.NetworkError)


class ConvertCurrencyTests(ApiTestCase):
    """Сценарии 2–4 и 15–16: конвертация сумм и точность Decimal."""

    def test_results_are_immutable(self):
        self.respond(make_response(200, REAL_CONVERT_SUCCESS))
        conversion = current_api.convert_currency("10,50", "USD", "EUR")
        self.respond(make_response(200, REAL_CONVERT_SUCCESS))
        rate = current_api.get_exchange_rate("USD", "EUR")

        # Поле, свойство и новое имя — на любой поддерживаемой версии Python
        # присваивание даёт один и тот же понятный тип ошибки.
        for target, attribute, value in (
            (conversion, "converted_amount", Decimal(1)),
            (conversion, "rate", Decimal(1)),
            (conversion, "extra", 1),
            (rate, "rate", Decimal(1)),
            (rate, "extra", 1),
        ):
            with self.subTest(target=type(target).__name__, attribute=attribute):
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    setattr(target, attribute, value)

    def test_integer_amount(self):
        self.respond(make_response(200, CONVERT_EXAMPLE))

        result = current_api.convert_currency(10, "USD", "EUR")

        self.assertIsInstance(result, current_api.ConversionResult)
        self.assertIsInstance(result.converted_amount, Decimal)
        self.assertEqual(result.original_amount, Decimal(10))
        self.assertEqual((result.from_currency, result.to_currency), ("USD", "EUR"))
        self.assertEqual(result.rate, Decimal("0.813399"))
        self.assertEqual(result.converted_amount, Decimal("8.13399"))
        self.assertEqual(result.timestamp, 1519328414)
        self.assertEqual(request_params(self.http_get)["amount"], "10")

    def test_fractional_amount(self):
        # Список, а не словарь: Decimal("10.50") и 10.5 численно равны и были бы одним ключом.
        cases = [
            (Decimal("10.50"), "10.50", Decimal("10.50")),
            (10.5, "10.5", Decimal("10.5")),
            ("10,5", "10.5", Decimal("10.5")),
            ("1 000,50", "1000.50", Decimal("1000.50")),
        ]
        for amount, sent, parsed in cases:
            with self.subTest(amount=amount):
                self.respond(make_response(200, success_body("0.813399", "8.54068950", amount=10.5)))
                result = current_api.convert_currency(amount, "USD", "EUR")
                self.assertEqual(request_params(self.http_get)["amount"], sent)
                self.assertEqual(result.original_amount, parsed)
                # Целевая сумма — ответ сервера, а не произведение на округлённый курс.
                self.assertEqual(result.converted_amount, Decimal("8.54068950"))

    def test_same_currency(self):
        self.respond(make_response(200, success_body("1", "100", to="USD", amount=100)))

        result = current_api.convert_currency(100, "USD", "USD")

        self.assertEqual(result.rate, Decimal("1"))
        self.assertEqual(result.converted_amount, Decimal("100"))
        self.assertEqual(request_params(self.http_get), {"access_key": API_KEY, "from": "USD", "to": "USD", "amount": "100"})

    def test_decimal_precision(self):
        # Реальный ответ сервера: quote округлён до 5 знаков, а result точнее,
        # чем сумма * quote (10.50 * 0.93374 = 9.80427). Берётся result.
        self.respond(make_response(200, REAL_CONVERT_SUCCESS))

        result = current_api.convert_currency("10,50", "USD", "EUR")

        self.assertEqual(result.converted_amount, Decimal("9.804273"))
        self.assertEqual(result.rate, Decimal("0.93374"))
        self.assertEqual(result.original_amount, Decimal("10.50"))
        self.assertEqual(result.timestamp, 1798200845)

        # Числа не проходят через float: 0.1 остаётся ровно 0.1.
        self.respond(make_response(200, success_body("0.1", "0.3", amount=1)))
        result = current_api.convert_currency(1, "USD", "EUR")
        self.assertEqual(str(result.rate), "0.1")
        self.assertEqual(str(result.converted_amount), "0.3")

        # Модуль не округляет ответ сервера и не «чистит» его самостоятельно.
        self.respond(make_response(200, success_body("1.1", "3.3000000000000003", amount=3)))
        result = current_api.convert_currency(3, "USD", "EUR")
        self.assertEqual(str(result.converted_amount), "3.3000000000000003")

    def test_amount_is_sent_without_exponent(self):
        for amount, sent in ((Decimal("1E+2"), "100"), (Decimal("1E-7"), "0.0000001"), ("2e3", "2000")):
            with self.subTest(amount=amount):
                self.respond(make_response(200, CONVERT_EXAMPLE))
                current_api.convert_currency(amount, "USD", "EUR")
                self.assertEqual(request_params(self.http_get)["amount"], sent)

    def test_zero_and_negative_amounts(self):
        for amount in (0, -5, Decimal("-0.01"), "0", "-10,50", Decimal("0E-10"), 0.0):
            with self.subTest(amount=amount):
                with self.assertRaises(current_api.InvalidAmountError):
                    current_api.convert_currency(amount, "USD", "EUR")
        self.http_get.assert_not_called()

    def test_non_numeric_and_non_finite_amounts(self):
        for amount in (None, "abc", "", "10 USD", [100], True, Decimal("NaN"), Decimal("sNaN"), float("nan"), float("inf"), "Infinity"):
            with self.subTest(amount=amount):
                with self.assertRaises(current_api.InvalidAmountError):
                    current_api.convert_currency(amount, "USD", "EUR")
        self.http_get.assert_not_called()

    def test_amount_out_of_range(self):
        too_small = current_api.MIN_AMOUNT / 10
        too_large = current_api.MAX_AMOUNT + 1
        for amount in (too_small, too_large):
            with self.subTest(amount=amount):
                with self.assertRaises(current_api.InvalidAmountError):
                    current_api.convert_currency(amount, "USD", "EUR")
        self.http_get.assert_not_called()

    def test_currency_is_validated_before_request(self):
        for currency in ("US", "USDT", "US1", "доллар", "", None, 123, "XXX"):
            with self.subTest(currency=currency):
                with self.assertRaises(current_api.InvalidCurrencyError):
                    current_api.convert_currency(10, currency, "EUR")
                with self.assertRaises(current_api.InvalidCurrencyError):
                    current_api.convert_currency(10, "USD", currency)
        self.http_get.assert_not_called()


class ErrorHandlingTests(ApiTestCase):
    """Сценарии 8–14 и обработка сбоев транспорта."""

    def test_invalid_api_key(self):
        self.respond(make_response(401, REAL_INVALID_KEY))

        with self.assertRaises(current_api.AuthenticationError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        self.assertIsInstance(caught.exception, current_api.APIError)
        self.assertEqual(caught.exception.http_status, 401)
        self.assertEqual(caught.exception.error_type, "invalid_access_key")
        self.assertEqual(caught.exception.error_code, 101)
        self.assertIn("You have not supplied a valid API Access Key", str(caught.exception))

    def test_missing_key_reported_by_server(self):
        self.respond(make_response(401, REAL_MISSING_KEY))

        with self.assertRaises(current_api.AuthenticationError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(caught.exception.error_type, "missing_access_key")

    def test_missing_api_key_locally(self):
        with mock.patch.dict(os.environ), mock.patch.object(current_api, "load_dotenv", return_value=False) as dotenv:
            os.environ.pop(current_api.API_KEY_ENV_VAR, None)
            with self.assertRaises(current_api.MissingAPIKeyError) as caught:
                current_api.get_exchange_rate("USD", "EUR")
            dotenv.assert_called_once_with(current_api._DOTENV_PATH, override=False)
        self.assertIsInstance(caught.exception, current_api.AuthenticationError)
        self.http_get.assert_not_called()

    def test_blank_api_key_is_treated_as_missing(self):
        self.enterContext(mock.patch.dict(os.environ, {current_api.API_KEY_ENV_VAR: "   "}))

        with self.assertRaises(current_api.MissingAPIKeyError):
            current_api.get_exchange_rate("USD", "EUR")
        self.http_get.assert_not_called()

    def test_dotenv_is_used_when_environment_has_no_key(self):
        def load_dotenv(path, override):
            self.assertEqual(path, current_api._DOTENV_PATH)
            self.assertFalse(override)
            os.environ[current_api.API_KEY_ENV_VAR] = API_KEY

        with mock.patch.dict(os.environ), mock.patch.object(current_api, "load_dotenv", side_effect=load_dotenv):
            os.environ.pop(current_api.API_KEY_ENV_VAR, None)
            self.respond(make_response(200, CONVERT_EXAMPLE))
            current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(request_params(self.http_get)["access_key"], API_KEY)

    def test_server_unavailable(self):
        self.always(requests.ConnectionError("Name or service not known"))

        with self.assertRaises(current_api.NetworkError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        self.assertIs(type(caught.exception), current_api.NetworkError)
        # Первая попытка плюс MAX_RETRIES повтора.
        self.assertEqual(self.http_get.call_count, current_api.MAX_RETRIES + 1)

    def test_timeout(self):
        for exception in (requests.ConnectTimeout("timed out"), requests.ReadTimeout("read timed out")):
            with self.subTest(exception=type(exception).__name__):
                self.http_get.reset_mock()
                self.always(exception)
                with self.assertRaises(current_api.APITimeoutError) as caught:
                    current_api.get_exchange_rate("USD", "EUR")
                self.assertIn("10", str(caught.exception))
                self.assertEqual(self.http_get.call_count, current_api.MAX_RETRIES + 1)

    def test_timeout_is_a_network_error(self):
        self.assertTrue(issubclass(current_api.APITimeoutError, current_api.NetworkError))
        self.always(requests.ReadTimeout("read timed out"))
        with self.assertRaises(current_api.NetworkError):
            current_api.get_exchange_rate("USD", "EUR")

    def test_http_error(self):
        self.respond(make_response(500, INTERNAL_ERROR))

        with self.assertRaises(current_api.APIError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        # Общая ошибка API, а не одна из специализированных.
        self.assertIs(type(caught.exception), current_api.APIError)
        self.assertEqual((caught.exception.http_status, caught.exception.error_type, caught.exception.error_code), (500, "internal_error", 0))
        # Ошибку сервера вида 500 повторять бессмысленно — один запрос.
        self.assertEqual(self.http_get.call_count, 1)

    def test_not_found(self):
        self.respond(make_response(404, NOT_FOUND))

        with self.assertRaises(current_api.APIError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        self.assertIs(type(caught.exception), current_api.APIError)
        self.assertEqual((caught.exception.http_status, caught.exception.error_code), (404, 404))

    def test_gateway_error_is_retried_then_reported(self):
        self.always(make_response(502, b"<html>Bad Gateway</html>", "text/html"))

        with self.assertRaises(current_api.APIError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        self.assertIn("502", str(caught.exception))
        self.assertEqual(self.http_get.call_count, current_api.MAX_RETRIES + 1)

    def test_invalid_json(self):
        for body in (b"<html>Service Unavailable</html>", b"", b"not json at all", b'{"success": true,'):
            with self.subTest(body=body):
                self.respond(make_response(200, body))
                with self.assertRaises(current_api.APIError) as caught:
                    current_api.get_exchange_rate("USD", "EUR")
                self.assertIn("JSON", str(caught.exception))

    def test_json_that_is_not_an_object(self):
        for body in (b"[]", b"null", b'"ok"', b"42"):
            with self.subTest(body=body):
                self.respond(make_response(200, body))
                with self.assertRaises(current_api.APIError) as caught:
                    current_api.get_exchange_rate("USD", "EUR")
                self.assertIn("JSON-объектом", str(caught.exception))

    def test_unsuccessful_conversion(self):
        responses = {
            "success is false, no error object": make_response(200, b'{"success": false}'),
            "success is missing": make_response(200, b'{"info": {"quote": 1}, "result": 1}'),
            "success is a string, not boolean": make_response(200, b'{"success": "true", "result": 1}'),
            "result is missing": make_response(200, b'{"success": true, "info": {"quote": 1.1}}'),
            "result is not a number": make_response(200, b'{"success": true, "result": "abc"}'),
            "result is zero": make_response(200, b'{"success": true, "info": {"quote": 1}, "result": 0}'),
            "result is negative": make_response(200, b'{"success": true, "info": {"quote": 1}, "result": -5}'),
            "neither rate nor result": make_response(200, b'{"success": true, "query": {}}'),
        }
        for name, response in responses.items():
            with self.subTest(name=name):
                self.respond(response)
                with self.assertRaises(current_api.APIError) as caught:
                    current_api.get_exchange_rate("USD", "EUR")
                self.assertIsNone(caught.exception.http_status)

    def test_result_under_legacy_field_name_is_accepted(self):
        self.respond(make_response(200, b'{"success": true, "info": {"quote": 2}, "conversion_result": 20}'))

        result = current_api.convert_currency(10, "USD", "EUR")

        self.assertEqual(result.converted_amount, Decimal(20))

    def test_free_plan_restricts_convert(self):
        self.respond(make_response(403, PLAN_RESTRICTED))

        with self.assertRaises(current_api.PlanRestrictedError) as caught:
            current_api.convert_currency(10, "USD", "EUR")

        self.assertEqual((caught.exception.http_status, caught.exception.error_type), (403, "function_access_restricted"))
        self.assertIn("Basic", str(caught.exception))
        self.assertEqual(self.http_get.call_count, 1)

    def test_rate_limit(self):
        # Реальный ответ: сервер ограничил частоту уже на втором запросе подряд.
        self.always(make_response(429, REAL_RATE_LIMIT))

        with self.assertRaises(current_api.RateLimitError) as caught:
            current_api.convert_currency(10, "USD", "EUR")

        self.assertEqual((caught.exception.http_status, caught.exception.error_type, caught.exception.error_code), (429, "rate_limit_reached", 106))
        # Лимит частоты повторами не лечится — один запрос.
        self.assertEqual(self.http_get.call_count, 1)

    def test_currency_not_supported_by_api(self):
        self.respond(make_response(400, error_body(202, "invalid_to_currency", "You have provided an invalid Currency Code.")))

        with self.assertRaises(current_api.CurrencyNotSupportedError) as caught:
            current_api.convert_currency(10, "USD", "EUR")

        self.assertEqual(caught.exception.currency, "EUR")
        self.assertEqual(caught.exception.http_status, 400)

        self.respond(make_response(400, error_body(202, "invalid_from_currency", "invalid")))
        with self.assertRaises(current_api.CurrencyNotSupportedError) as caught:
            current_api.get_exchange_rate("USD", "EUR")
        self.assertEqual(caught.exception.currency, "USD")

    def test_invalid_amount_reported_by_api(self):
        self.respond(make_response(400, error_body(403, "invalid_conversion_amount", "You have provided an invalid Amount.")))

        with self.assertRaises(current_api.InvalidAmountError) as caught:
            current_api.convert_currency(10, "USD", "EUR")

        self.assertEqual(caught.exception.http_status, 400)
        self.assertEqual(self.http_get.call_count, 1)

    def test_recovers_after_transient_failure(self):
        self.respond(requests.ConnectionError("reset"), requests.ReadTimeout("slow"), make_response(200, CONVERT_EXAMPLE))

        rate = current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(rate.rate, Decimal("0.813399"))
        self.assertEqual(self.http_get.call_count, 3)

    def test_recovers_after_gateway_error(self):
        self.respond(make_response(503, b"", "text/html"), make_response(200, CONVERT_EXAMPLE))

        rate = current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(rate.rate, Decimal("0.813399"))
        self.assertEqual(self.http_get.call_count, 2)

    def test_error_type_fallback_by_http_status(self):
        cases = {
            401: current_api.AuthenticationError,
            403: current_api.PlanRestrictedError,
            429: current_api.RateLimitError,
            500: current_api.APIError,
        }
        for status, exception_type in cases.items():
            with self.subTest(status=status):
                self.respond(make_response(status, b'{"success": false, "error": {"info": "no type here"}}'))
                with self.assertRaises(exception_type) as caught:
                    current_api.get_exchange_rate("USD", "EUR")
                self.assertIs(type(caught.exception), exception_type)
                self.assertIsNone(caught.exception.error_type)

    def test_non_network_request_failure(self):
        self.always(requests.exceptions.InvalidURL("Invalid URL"))

        with self.assertRaises(current_api.NetworkError):
            current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(self.http_get.call_count, 1)

    def test_string_error_code_is_preserved(self):
        self.respond(make_response(403, b'{"success": false, "error": {"code": "function_access_restricted", "type": "function_access_restricted", "info": "Access Restricted."}}'))

        with self.assertRaises(current_api.PlanRestrictedError) as caught:
            current_api.get_exchange_rate("USD", "EUR")

        self.assertEqual(caught.exception.error_code, "function_access_restricted")

    def test_api_key_never_leaks_into_exceptions_or_logs(self):
        url_with_key = f"/convert?access_key={API_KEY}&from=USD&to=EUR&amount=1"
        outcomes = {
            "network": requests.ConnectionError(f"Max retries exceeded with url: {url_with_key}"),
            "timeout": requests.ReadTimeout(f"Read timed out. url: {url_with_key}"),
            "server echoed the key": make_response(401, REAL_INVALID_KEY.replace(b"support@apilayer.com", API_KEY.encode())),
            "plan": make_response(403, PLAN_RESTRICTED),
            "gateway": make_response(502, f"<html>{API_KEY}</html>".encode(), "text/html"),
        }
        for name, outcome in outcomes.items():
            with self.subTest(name=name):
                self.always(outcome)
                with self.assertLogs(current_api.logger, level="DEBUG") as logs:
                    with self.assertRaises(current_api.APIError) as caught:
                        current_api.get_exchange_rate("USD", "EUR")
                text = str(caught.exception) + "".join(traceback.format_exception(caught.exception)) + "".join(logs.output)
                self.assertNotIn(API_KEY, text)

    def test_urllib3_debug_log_is_redacted(self):
        urllib3_logger = logging.getLogger("urllib3.connectionpool")

        with self.assertLogs(urllib3_logger, level="DEBUG") as logs:
            urllib3_logger.debug(
                '%s://%s:%s "%s %s %s" %s %s',
                "https", "api.exchangerate.host", "443", "GET",
                f"/convert?access_key={API_KEY}&from=USD&to=EUR&amount=1",
                "HTTP/1.1", 200, None,
            )

        self.assertNotIn(API_KEY, "".join(logs.output))
        self.assertIn("access_key=***&from=USD", "".join(logs.output))


class CurrencySupportTests(ApiTestCase):
    """Проверка конкретной валюты реальным запросом конвертации."""

    def test_true_when_api_converts(self):
        self.respond(make_response(200, success_body("0.9", "0.9", from_="EUR", to="USD", amount=1)))

        self.assertTrue(current_api.is_currency_supported("eur"))

        self.assertEqual(request_params(self.http_get), {"access_key": API_KEY, "from": "EUR", "to": "USD", "amount": "1"})

    def test_false_when_api_rejects_currency(self):
        self.respond(make_response(400, error_body(202, "invalid_from_currency", "invalid")))

        self.assertFalse(current_api.is_currency_supported("EUR"))

    def test_other_errors_propagate(self):
        self.respond(make_response(403, PLAN_RESTRICTED))

        with self.assertRaises(current_api.PlanRestrictedError):
            current_api.is_currency_supported("EUR")

    def test_validates_both_currencies_before_request(self):
        with self.assertRaises(current_api.InvalidCurrencyError):
            current_api.is_currency_supported("XXX")
        with self.assertRaises(current_api.InvalidCurrencyError):
            current_api.is_currency_supported("EUR", against="zzz")
        self.http_get.assert_not_called()


class ReferenceDataTests(unittest.TestCase):
    """Локальные справочники: сценарии 5–8."""

    def test_examples_from_specification(self):
        for country, currency in (("Россия", "RUB"), ("Китай", "CNY"), ("Германия", "EUR"), ("Турция", "TRY"), ("Япония", "JPY"), ("США", "USD"), ("Великобритания", "GBP")):
            with self.subTest(country=country):
                self.assertEqual(current_api.get_currency_by_country(country).currency, currency)

    def test_english_names(self):
        for country, currency in (("Russia", "RUB"), ("China", "CNY"), ("Germany", "EUR"), ("Turkey", "TRY"), ("Japan", "JPY"), ("United States", "USD"), ("United Kingdom", "GBP")):
            with self.subTest(country=country):
                self.assertEqual(current_api.get_currency_by_country(country).currency, currency)

    def test_alternative_names(self):
        cases = {
            "РФ": "RUB", "Russian Federation": "RUB", "Белоруссия": "BYN", "Голландия": "EUR",
            "Deutschland": "EUR", "ФРГ": "EUR", "Англия": "GBP", "England": "GBP", "UK": "GBP",
            "USA": "USD", "US": "USD", "U.S.A.": "USD", "America": "USD", "Америка": "USD",
            "Соединённые Штаты Америки": "USD", "КНР": "CNY", "PRC": "CNY", "КНДР": "KPW",
            "ОАЭ": "AED", "UAE": "AED", "ЮАР": "ZAR", "Сиам": "THB",
            "Бирма": "MMK", "Persia": "IRR", "Персия": "IRR", "Цейлон": "LKR", "Ceylon": "LKR",
            "Holland": "EUR", "Чехия": "CZK", "Czech Republic": "CZK", "Кыргызстан": "KGS",
            "Тёркс и Кайкос": "USD", "Теркс и Кайкос": "USD", "Макао": "MOP", "Macao": "MOP",
            "Сао-Томе": "STN", "Восточный Тимор": "USD", "East Timor": "USD",
        }
        for country, currency in cases.items():
            with self.subTest(country=country):
                self.assertEqual(current_api.get_currency_by_country(country).currency, currency)

    def test_names_ignore_case_spacing_and_diacritics(self):
        cases = {
            "  ТУРЦИЯ  ": "TRY", "türkiye": "TRY", "TURKEY": "TRY",
            "COTE D'IVOIRE": "XOF", "Côte d'Ivoire": "XOF", "Ivory Coast": "XOF",
            "Кот-д'Ивуар": "XOF", "Кот-д’Ивуар": "XOF", "Берег Слоновой Кости": "XOF",
            "Гонконг": "HKD", "Cabo Verde": "CVE", "Cape Verde": "CVE",
            "ПАПУА - НОВАЯ ГВИНЕЯ": "PGK", "Сан-Марино": "EUR",
        }
        for country, currency in cases.items():
            with self.subTest(country=country):
                self.assertEqual(current_api.get_currency_by_country(country).currency, currency)

    def test_iso_country_codes(self):
        for code, currency in (("RU", "RUB"), ("ru", "RUB"), ("RUS", "RUB"), ("US", "USD"), ("usa", "USD"), ("CN", "CNY"), ("DE", "EUR"), ("JP", "JPY"), ("GB", "GBP"), ("XK", "EUR")):
            with self.subTest(code=code):
                self.assertEqual(current_api.get_currency_by_country(code).currency, currency)

    def test_unknown_country(self):
        for country in ("Атлантида", "Atlantis", "Wakanda", "", "   ", "RUB", None, 42):
            with self.subTest(country=country):
                with self.assertRaises(current_api.UnknownCountryError):
                    current_api.get_currency_by_country(country)

    def test_ambiguous_names_are_not_guessed(self):
        # «Корея» и «Конго» подходят двум странам сразу — модуль не выбирает за пользователя.
        for country in ("Корея", "Korea", "Конго", "Congo"):
            with self.subTest(country=country):
                with self.assertRaises(current_api.UnknownCountryError):
                    current_api.get_currency_by_country(country)

    def test_multi_currency_country_requires_manual_choice(self):
        cases = {
            "Зимбабве": ("ZWG", "USD", "ZAR", "GBP", "AUD", "BWP", "CNY", "INR", "JPY"),
            "Панама": ("PAB", "USD"),
            "Бутан": ("BTN", "INR"),
            "Намибия": ("NAD", "ZAR"),
            "Лесото": ("LSL", "ZAR"),
            "Эсватини": ("SZL", "ZAR"),
            "Палестина": ("ILS", "JOD", "EGP"),
        }
        for country, expected in cases.items():
            with self.subTest(country=country):
                found = current_api.get_currency_by_country(country)
                self.assertTrue(found.is_ambiguous)
                self.assertIsNone(found.currency)
                self.assertEqual(found.currencies, expected)

    def test_territory_without_its_own_currency(self):
        found = current_api.get_currency_by_country("Антарктида")

        self.assertTrue(found.is_ambiguous)
        self.assertEqual(found.currencies, ())

    def test_single_currency_country(self):
        found = current_api.get_currency_by_country("Япония")

        self.assertFalse(found.is_ambiguous)
        self.assertEqual(found.currency, "JPY")
        self.assertEqual((found.country, found.country_en, found.iso_alpha2, found.iso_alpha3), ("Япония", "Japan", "JP", "JPN"))

    def test_country_result_is_immutable(self):
        found = current_api.get_currency_by_country("Япония")

        # Поле, свойство и новое имя — на любой поддерживаемой версии Python
        # присваивание даёт один и тот же понятный тип ошибки.
        with self.assertRaises(dataclasses.FrozenInstanceError):
            found.country_en = "Nippon"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            found.currency = "USD"
        with self.assertRaises(dataclasses.FrozenInstanceError):
            found.extra = 1
        self.assertEqual((found.country_en, found.currency), ("Japan", "JPY"))

    def test_supported_currencies(self):
        currencies = current_api.get_supported_currencies()

        self.assertIsInstance(currencies, tuple)
        self.assertEqual(currencies, tuple(sorted(set(currencies))))
        self.assertGreater(len(currencies), 100)
        for code in ("USD", "EUR", "RUB", "CNY", "TRY", "JPY", "GBP", "CHF"):
            self.assertIn(code, currencies)
        self.assertTrue(all(isinstance(current_api.SUPPORTED_CURRENCIES[code], str) for code in currencies))

    def test_validate_currency_normalizes(self):
        self.assertEqual(current_api.validate_currency(" usd "), "USD")
        self.assertEqual(current_api.validate_currency("rUb"), "RUB")
        self.assertEqual(current_api.validate_currency("eur"), "EUR")

    def test_unknown_currency_format(self):
        for currency in ("US", "USDT", "U1D", "US-D", "доллар", "", "   "):
            with self.subTest(currency=currency):
                with self.assertRaises(current_api.InvalidCurrencyError) as caught:
                    current_api.validate_currency(currency)
                self.assertIn("некорректный код валюты", str(caught.exception).lower())

        for currency in (None, 123, ["USD"]):
            with self.subTest(currency=currency):
                with self.assertRaises(current_api.InvalidCurrencyError) as caught:
                    current_api.validate_currency(currency)
                self.assertIn("должен быть строкой", str(caught.exception))

    def test_unknown_currency(self):
        for currency in ("XXX", "AAA", "BTC", "ETH"):
            with self.subTest(currency=currency):
                with self.assertRaises(current_api.InvalidCurrencyError) as caught:
                    current_api.validate_currency(currency)
                self.assertIn(currency, str(caught.exception))
                self.assertIn("отсутствует в справочнике", str(caught.exception))

    def test_every_iso_country_is_present(self):
        present = {entry.iso_alpha2 for entry in current_api._COUNTRY_BY_ISO.values()}
        self.assertEqual(set(ISO3166_ALPHA2) - present, set())

    def test_reference_tables_are_consistent(self):
        rows = current_api._parse_country_table(current_api._COUNTRY_TABLE)
        entries = [entry for entry, _ in rows]
        # Объекты сравниваются по значению: при повторном разборе создаются новые экземпляры.
        def keys(items):
            return {(item.country_en, item.iso_alpha2) for item in items}

        used = {currency for entry in entries for currency in entry.currencies}
        # Каждая валюта справочника — валюта хотя бы одной страны, и наоборот.
        self.assertEqual(set(current_api.SUPPORTED_CURRENCIES), used)
        # Ни одна страна не потерялась при сборке индексов.
        self.assertEqual(keys(current_api._COUNTRY_INDEX.values()), keys(entries))
        with_iso = [entry for entry in entries if entry.iso_alpha2 is not None]
        self.assertEqual(keys(current_api._COUNTRY_BY_ISO.values()), keys(with_iso))
        # У каждой страны есть валюта, кроме Антарктиды, где своей валюты нет.
        self.assertEqual([entry.country_en for entry in entries if not entry.currencies], ["Antarctica"])

    def test_cyrillic_letters_survive_normalization(self):
        self.assertEqual(current_api._normalize_name("Йемен"), "йемен")
        self.assertEqual(current_api._normalize_name("Китай"), "китай")
        self.assertEqual(current_api._normalize_name("Ёлкина Страна"), "елкина страна")


class ImportSafetyTests(unittest.TestCase):
    """Требования к самому модулю."""

    def test_import_performs_no_http_requests(self):
        with mock.patch("requests.get", side_effect=AssertionError("HTTP-запрос при импорте")) as get, mock.patch(
            "requests.sessions.Session.send", side_effect=AssertionError("HTTP-запрос при импорте")
        ) as send:
            importlib.reload(current_api)

        get.assert_not_called()
        send.assert_not_called()

    def test_module_has_no_telegram_or_sqlite_dependencies(self):
        tree = ast.parse(inspect.getsource(current_api))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])

        self.assertEqual(imported & {"requests", "dotenv"}, {"requests", "dotenv"})
        self.assertEqual(imported & {"telebot", "pytelegrambotapi", "aiogram", "sqlite3"}, set())

    def test_public_api_is_exported(self):
        for name in current_api.__all__:
            self.assertTrue(hasattr(current_api, name), name)
        for name in ("get_exchange_rate", "convert_currency", "get_supported_currencies", "get_currency_by_country", "validate_currency"):
            self.assertIn(name, current_api.__all__)
            self.assertTrue(callable(getattr(current_api, name)), name)

    def test_exception_hierarchy(self):
        api_error = current_api.APIError
        for exception in (current_api.AuthenticationError, current_api.PlanRestrictedError, current_api.RateLimitError, current_api.CurrencyNotSupportedError, current_api.NetworkError, current_api.InvalidAmountError, current_api.InvalidCurrencyError, current_api.UnknownCountryError):
            self.assertTrue(issubclass(exception, api_error), exception.__name__)
        self.assertTrue(issubclass(current_api.MissingAPIKeyError, current_api.AuthenticationError))
        self.assertTrue(issubclass(current_api.APITimeoutError, current_api.NetworkError))

    def test_module_is_importable_standalone(self):
        completed = subprocess.run(
            [sys.executable, "-c", "import current_api; print(current_api.CONVERT_URL)"],
            cwd=PROJECT_ROOT, capture_output=True, text=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "https://api.exchangerate.host/convert")


if __name__ == "__main__":
    unittest.main()
