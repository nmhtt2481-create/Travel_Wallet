"""Работа с сервисом валютных курсов ``api.exchangerate.host`` для бота Travel Wallet.

Модуль общается ровно с одним endpoint'ом — ``GET https://api.exchangerate.host/convert`` —
и не содержит Telegram-обработчиков, работы с SQLite и интерфейса пользователя.
Импорт модуля не выполняет HTTP-запросов.

API-ключ
--------
Ключ читается из переменной окружения ``EXCHANGERATE_API_KEY``. Если она не задана,
модуль пытается загрузить файл ``.env``, лежащий рядом с ``current_api.py`` (python-dotenv).
В исходном коде ключ не хранится; в логи и сообщения исключений он не попадает.

Что важно знать о тарифах и лимитах
-----------------------------------
Проверено 25.12.2026 на тарифе Free: ``/convert`` отвечает успешно, хотя на странице
тарифов exchangerate.host функция «Currency Conversion» указана начиная с Basic —
доступность определяется тарифом ключа, а не этой таблицей. Если тариф всё же не включает
``/convert``, сервер отвечает HTTP 403 с типом ошибки ``function_access_restricted`` —
модуль превращает такой ответ в :class:`PlanRestrictedError`.

Лимиты Free из заголовков ответа: квота 100 запросов в месяц (``x-quota-limit``) и частота
1 запрос за очень короткий интервал (``x-rate-limit``): второй запрос в ту же секунду
получает HTTP 429 ``rate_limit_reached``. Модуль не повторяет такие запросы — это
:class:`RateLimitError`; боту нужно кэшировать курсы и не запрашивать одно и то же повторно.

Единый формат результатов
-------------------------
Все денежные величины — :class:`decimal.Decimal`, без округления: окончательное
округление определяет финансовый модуль приложения. Числа из ответа API разбираются
сразу в ``Decimal`` (``json.loads(parse_float=Decimal)``), поэтому ``float`` в финансовых
расчётах не участвует. Целевая сумма — это поле ``result`` из ответа сервера: сервер
считает его по внутреннему курсу повышенной точности, а ``info.quote`` передаёт
округлённым, так что ``сумма * курс`` уступает ему в точности. Функции возвращают
неизменяемые объекты:

* :class:`ExchangeRate` — курс между двумя валютами;
* :class:`ConversionResult` — результат конвертации суммы;
* :class:`CountryCurrency` — валюта (валюты) страны.

Исключения
----------
Все ошибки модуля наследуются от :class:`APIError`::

    APIError
    ├── AuthenticationError          неверный ключ, неактивная или заблокированная учётная запись
    │   └── MissingAPIKeyError       ключ не задан — запрос даже не отправлялся
    ├── PlanRestrictedError          тариф не поддерживает функцию
    ├── RateLimitError               исчерпан лимит запросов
    ├── CurrencyNotSupportedError    API не поддерживает валюту
    ├── NetworkError                 не удалось соединиться с сервером
    │   └── APITimeoutError          сервер не ответил за отведённое время
    ├── InvalidAmountError           некорректная сумма
    ├── InvalidCurrencyError         некорректный код валюты
    └── UnknownCountryError          страна не найдена в справочнике

Справочники
-----------
Локальные справочники валют и стран — это список валют, с которыми работает *приложение*,
а не перечень возможностей API. Наличие кода в справочнике не гарантирует, что API его
поддерживает: конкретную валюту можно проверить реальным запросом через
:func:`is_currency_supported`.
"""

from __future__ import annotations

import logging
import os
import re
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Any, NoReturn

import requests
from dotenv import load_dotenv

__all__ = [
    "APIError",
    "AuthenticationError",
    "MissingAPIKeyError",
    "PlanRestrictedError",
    "RateLimitError",
    "CurrencyNotSupportedError",
    "NetworkError",
    "APITimeoutError",
    "InvalidAmountError",
    "InvalidCurrencyError",
    "UnknownCountryError",
    "ExchangeRate",
    "ConversionResult",
    "CountryCurrency",
    "SUPPORTED_CURRENCIES",
    "get_exchange_rate",
    "convert_currency",
    "get_supported_currencies",
    "get_currency_by_country",
    "validate_currency",
    "is_currency_supported",
]

# --------------------------------------------------------------------------- #
#  Константы
# --------------------------------------------------------------------------- #

API_BASE_URL = "https://api.exchangerate.host"
CONVERT_URL = f"{API_BASE_URL}/convert"
API_KEY_ENV_VAR = "EXCHANGERATE_API_KEY"

#: (тайм-аут соединения, тайм-аут чтения), секунды.
REQUEST_TIMEOUT: tuple[float, float] = (5.0, 10.0)
#: Число повторных попыток после первого запроса при временных сбоях.
MAX_RETRIES = 2
#: Пауза перед первым повтором; каждый следующий повтор вдвое длиннее.
RETRY_BACKOFF_SECONDS = 0.5
#: Допустимый диапазон суммы конвертации.
MIN_AMOUNT = Decimal("0.00000001")
MAX_AMOUNT = Decimal("1000000000000000")

_PLAN_HINT = (
    " Тариф подписки не включает конвертацию: по странице тарифов exchangerate.host "
    "функция «Currency Conversion» доступна с тарифа Basic."
)

# --------------------------------------------------------------------------- #
#  Логирование
# --------------------------------------------------------------------------- #

logger = logging.getLogger(__name__)

_ACCESS_KEY_IN_URL_RE = re.compile(r"(access_key=)[^&\s\"'<>]+", re.IGNORECASE)


class _AccessKeyRedactionFilter(logging.Filter):
    """Скрывает значение ``access_key`` в чужих записях лога.

    urllib3 на уровне DEBUG печатает строку запроса целиком, а ключ передаётся
    в query string, поэтому без фильтра он оказался бы в логах.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        redacted = _ACCESS_KEY_IN_URL_RE.sub(r"\g<1>***", message)
        if redacted != message:
            record.msg = redacted
            record.args = ()
        return True


def _install_access_key_redaction() -> None:
    """Подключает фильтр сокрытия ключа к логгерам, печатающим URL запроса."""
    for logger_name in ("urllib3.connectionpool", "requests.packages.urllib3.connectionpool"):
        target = logging.getLogger(logger_name)
        if not any(isinstance(item, _AccessKeyRedactionFilter) for item in target.filters):
            target.addFilter(_AccessKeyRedactionFilter())


_install_access_key_redaction()

# --------------------------------------------------------------------------- #
#  Исключения
# --------------------------------------------------------------------------- #


class APIError(Exception):
    """Базовая ошибка API: любое исключение модуля наследуется от этого класса.

    Атрибуты ``http_status``, ``error_type`` и ``error_code`` заполняются, когда ошибку
    вернул сервер exchangerate.host; для локальных проверок они равны ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        http_status: int | None = None,
        error_type: str | None = None,
        error_code: int | str | None = None,
    ) -> None:
        super().__init__(message)
        self.http_status = http_status
        self.error_type = error_type
        self.error_code = error_code


class AuthenticationError(APIError):
    """Отказ авторизации: неверный ключ, неактивная или заблокированная учётная запись."""


class MissingAPIKeyError(AuthenticationError):
    """Ключ не задан ни в окружении, ни в ``.env`` — запрос даже не отправлялся."""


class PlanRestrictedError(APIError):
    """Тариф подписки не поддерживает функцию — так сервер отвечает на ``/convert``,
    если тариф ключа не включает конвертацию.
    """


class RateLimitError(APIError):
    """Исчерпан лимит запросов тарифа: дневной, месячный или по частоте."""


class CurrencyNotSupportedError(APIError):
    """API не поддерживает запрошенную валюту.

    Атрибут ``currency`` содержит код валюты, вызвавшей отказ, если его удалось
    определить по типу ошибки; иначе ``None``.
    """

    def __init__(self, message: str, *, currency: str | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.currency = currency


class NetworkError(APIError):
    """Не удалось соединиться с сервером или получить ответ."""


class APITimeoutError(NetworkError):
    """Сервер не ответил за отведённое время.

    Наследуется от :class:`NetworkError`, поэтому обработчик ``except NetworkError``
    ловит и тайм-ауты; специфичная обработка идёт веткой ``except APITimeoutError`` раньше.
    """


class InvalidAmountError(APIError):
    """Некорректная сумма: не число, не положительная, ``NaN``/``Infinity`` или вне диапазона."""


class InvalidCurrencyError(APIError):
    """Некорректный код валюты: не три латинские буквы либо код отсутствует в справочнике."""


class UnknownCountryError(APIError):
    """Страна не найдена в локальном справочнике."""


# --------------------------------------------------------------------------- #
#  Результаты
# --------------------------------------------------------------------------- #


# Классы результатов неизменяемые, но без slots=True: на Python 3.11 и 3.12 у
# frozen-dataclass со слотами присваивание любому не-полю даёт невнятный TypeError
# вместо FrozenInstanceError. Здесь поведение одинаковое на всех версиях.
@dataclass(frozen=True)
class ExchangeRate:
    """Курс между двумя валютами.

    Attributes:
        from_currency: Код исходной валюты.
        to_currency: Код целевой валюты.
        rate: Сколько единиц ``to_currency`` дают за 1 единицу ``from_currency`` —
            точное значение из ответа API, без округления.
        timestamp: Время курса по данным API (unix-секунды) либо ``None``,
            если API его не вернул.
        retrieved_at: Когда ответ получен (UTC, часы клиента).
        source: Endpoint, откуда получен курс.
    """

    from_currency: str
    to_currency: str
    rate: Decimal
    timestamp: int | None
    retrieved_at: datetime
    source: str


@dataclass(frozen=True)
class ConversionResult:
    """Результат конвертации суммы.

    Attributes:
        original_amount: Исходная сумма.
        from_currency: Исходная валюта.
        converted_amount: Сумма в целевой валюте — поле ``result`` из ответа API,
            без округления. Сервер считает его по внутреннему курсу повышенной
            точности, поэтому оно точнее, чем ``original_amount * rate``.
        to_currency: Целевая валюта.
        rate: Использованный курс (за 1 единицу исходной валюты) — поле ``info.quote``.
            Сервер передаёт его округлённым, так что произведение суммы на курс
            может отличаться от ``converted_amount`` в последних знаках.
        timestamp: Время курса по данным API (unix-секунды) либо ``None``.
        retrieved_at: Когда ответ получен (UTC, часы клиента).
        source: Endpoint, откуда получен курс.
    """

    original_amount: Decimal
    from_currency: str
    converted_amount: Decimal
    to_currency: str
    rate: Decimal
    timestamp: int | None
    retrieved_at: datetime
    source: str


@dataclass(frozen=True)
class CountryCurrency:
    """Валюта (валюты) страны.

    Это и есть «специальный результат» для стран с неоднозначным выбором: проверяйте
    :attr:`is_ambiguous` и в этом случае предложите пользователю выбрать из
    :attr:`currencies` вручную.

    Attributes:
        country: Название страны по-русски.
        country_en: Название страны по-английски.
        iso_alpha2: Код ISO 3166-1 alpha-2 либо ``None``, если официального кода нет.
        iso_alpha3: Код ISO 3166-1 alpha-3 либо ``None``.
        currencies: Кортеж кодов валют. Пустой, если у территории нет своей валюты.
    """

    country: str
    country_en: str
    iso_alpha2: str | None
    iso_alpha3: str | None
    currencies: tuple[str, ...]

    @property
    def is_ambiguous(self) -> bool:
        """``True``, если валют несколько или нет ни одной — нужен выбор пользователя."""
        return len(self.currencies) != 1

    @property
    def currency(self) -> str | None:
        """Единственная валюта страны либо ``None``, если выбор неоднозначен."""
        return self.currencies[0] if len(self.currencies) == 1 else None


AmountInput = int | float | str | Decimal

# --------------------------------------------------------------------------- #
#  Справочник валют приложения
# --------------------------------------------------------------------------- #

_CURRENCY_CODE_RE = re.compile(r"[A-Z]{3}")
_ISO_COUNTRY_CODE_RE = re.compile(r"[A-Za-z]{2,3}")


def _parse_currency_table(text: str) -> dict[str, str]:
    """Разбирает текстовый справочник формата «КОД|название»."""
    table: dict[str, str] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        code, separator, name = line.partition("|")
        code, name = code.strip(), name.strip()
        if not separator or not _CURRENCY_CODE_RE.fullmatch(code) or not name:
            raise ValueError(f"Ошибка в справочнике валют: {line!r}.")
        if code in table:
            raise ValueError(f"Код валюты {code} повторяется в справочнике.")
        table[code] = name
    if not table:
        raise ValueError("Справочник валют пуст.")
    return table


# Код валюты → название по-русски. Список валют, с которыми работает приложение;
# он не является перечнем валют, поддерживаемых API.
_CURRENCY_TABLE = """
AED|Дирхам ОАЭ
AFN|Афгани
ALL|Лек
AMD|Армянский драм
AOA|Кванза
ARS|Аргентинское песо
AUD|Австралийский доллар
AWG|Арубанский флорин
AZN|Азербайджанский манат
BAM|Конвертируемая марка
BBD|Барбадосский доллар
BDT|Така
BHD|Бахрейнский динар
BIF|Бурундийский франк
BMD|Бермудский доллар
BND|Брунейский доллар
BOB|Боливиано
BRL|Бразильский реал
BSD|Багамский доллар
BTN|Нгултрум
BWP|Пула
BYN|Белорусский рубль
BZD|Белизский доллар
CAD|Канадский доллар
CDF|Конголезский франк
CHF|Швейцарский франк
CLP|Чилийское песо
CNY|Китайский юань
COP|Колумбийское песо
CRC|Костариканский колон
CUP|Кубинское песо
CVE|Эскудо Кабо-Верде
CZK|Чешская крона
DJF|Джибутийский франк
DKK|Датская крона
DOP|Доминиканское песо
DZD|Алжирский динар
EGP|Египетский фунт
ERN|Накфа
ETB|Эфиопский быр
EUR|Евро
FJD|Фиджийский доллар
FKP|Фунт Фолклендских островов
GBP|Фунт стерлингов
GEL|Лари
GHS|Ганский седи
GIP|Гибралтарский фунт
GMD|Даласи
GNF|Гвинейский франк
GTQ|Кетсаль
GYD|Гайанский доллар
HKD|Гонконгский доллар
HNL|Лемпира
HTG|Гурд
HUF|Форинт
IDR|Индонезийская рупия
ILS|Новый израильский шекель
INR|Индийская рупия
IQD|Иракский динар
IRR|Иранский риал
ISK|Исландская крона
JMD|Ямайский доллар
JOD|Иорданский динар
JPY|Иена
KES|Кенийский шиллинг
KGS|Киргизский сом
KHR|Камбоджийский риель
KMF|Коморский франк
KPW|Северокорейская вона
KRW|Южнокорейская вона
KWD|Кувейтский динар
KYD|Доллар Каймановых островов
KZT|Тенге
LAK|Кип
LBP|Ливанский фунт
LKR|Шри-ланкийская рупия
LRD|Либерийский доллар
LSL|Лоти
LYD|Ливийский динар
MAD|Марокканский дирхам
MDL|Молдавский лей
MGA|Ариари
MKD|Денар
MMK|Кьят
MNT|Тугрик
MOP|Патака
MRU|Угия
MUR|Маврикийская рупия
MVR|Руфия
MWK|Малавийская квача
MXN|Мексиканское песо
MYR|Малайзийский ринггит
MZN|Метикал
NAD|Намибийский доллар
NGN|Найра
NIO|Золотая кордоба
NOK|Норвежская крона
NPR|Непальская рупия
NZD|Новозеландский доллар
OMR|Оманский риал
PAB|Бальбоа
PEN|Соль
PGK|Кина
PHP|Филиппинское песо
PKR|Пакистанская рупия
PLN|Злотый
PYG|Гуарани
QAR|Катарский риал
RON|Румынский лей
RSD|Сербский динар
RUB|Российский рубль
RWF|Руандийский франк
SAR|Саудовский риял
SBD|Доллар Соломоновых Островов
SCR|Сейшельская рупия
SDG|Суданский фунт
SEK|Шведская крона
SGD|Сингапурский доллар
SHP|Фунт Святой Елены
SLE|Леоне
SOS|Сомалийский шиллинг
SRD|Суринамский доллар
SSP|Южносуданский фунт
STN|Добра
SYP|Сирийский фунт
SZL|Лилангени
THB|Бат
TJS|Сомони
TMT|Новый туркменский манат
TND|Тунисский динар
TOP|Паанга
TRY|Турецкая лира
TTD|Доллар Тринидада и Тобаго
TWD|Новый тайваньский доллар
TZS|Танзанийский шиллинг
UAH|Гривна
UGX|Угандийский шиллинг
USD|Доллар США
UYU|Уругвайское песо
UZS|Узбекский сум
VES|Венесуэльский боливар
VND|Донг
VUV|Вату
WST|Тала
XAF|Центральноафриканский франк КФА
XCD|Восточно-карибский доллар
XCG|Карибский гульден
XOF|Западноафриканский франк КФА
XPF|Франк КФП
YER|Йеменский риал
ZAR|Рэнд
ZMW|Замбийская квача
ZWG|Зимбабвийский золотой (ZiG)
"""

#: Код валюты → название по-русски. Список валют, с которыми работает приложение;
#: он не является перечнем валют, поддерживаемых API.
SUPPORTED_CURRENCIES: Mapping[str, str] = MappingProxyType(_parse_currency_table(_CURRENCY_TABLE))


def validate_currency(currency: str) -> str:
    """Проверяет код валюты по формату и локальному справочнику приложения.

    Проверка локальная, без обращения к API. Наличие кода в справочнике **не означает**,
    что API гарантированно поддерживает эту валюту, — см. :func:`is_currency_supported`.

    Args:
        currency: Код валюты; регистр и пробелы по краям не важны (``' usd '`` → ``'USD'``).

    Returns:
        Нормализованный код в верхнем регистре.

    Raises:
        InvalidCurrencyError: Передано не строка, код не состоит из трёх латинских букв
            или его нет в :data:`SUPPORTED_CURRENCIES`.
    """
    if not isinstance(currency, str):
        raise InvalidCurrencyError(
            f"Код валюты должен быть строкой, получен {type(currency).__name__}."
        )
    code = currency.strip().upper()
    if not _CURRENCY_CODE_RE.fullmatch(code):
        raise InvalidCurrencyError(
            f"Некорректный код валюты «{currency}»: ожидаются три латинские буквы "
            "(например USD, EUR, RUB)."
        )
    if code not in SUPPORTED_CURRENCIES:
        raise InvalidCurrencyError(f"Валюта {code} отсутствует в справочнике приложения.")
    return code


def get_supported_currencies() -> tuple[str, ...]:
    """Возвращает коды валют, с которыми работает приложение, по алфавиту.

    Список берётся из локального справочника :data:`SUPPORTED_CURRENCIES` и **не является**
    полным актуальным перечнем валют API: модуль не обращается к endpoint'ам вроде ``/list``.
    Чтобы проверить конкретную валюту, используйте :func:`is_currency_supported`.
    """
    return tuple(sorted(SUPPORTED_CURRENCIES))


# --------------------------------------------------------------------------- #
#  Справочник стран
# --------------------------------------------------------------------------- #

_NON_ALNUM_RE = re.compile(r"[^0-9a-zа-яё]+")


def _normalize_name(value: str) -> str:
    """Приводит название к виду, нечувствительному к регистру, диакритике и знакам препинания."""
    letters: list[str] = []
    for char in unicodedata.normalize("NFD", value.strip().casefold()):
        if unicodedata.combining(char):
            # Диакритику снимаем только с латиницы: у кириллицы «й» раскладывается
            # на «и» + бревис, и терять бревис нельзя.
            if letters and "a" <= letters[-1] <= "z":
                continue
        letters.append(char)
    text = unicodedata.normalize("NFC", "".join(letters)).replace("ё", "е")
    return _NON_ALNUM_RE.sub(" ", text).strip()


def _parse_country_table(text: str) -> list[tuple[CountryCurrency, tuple[str, ...]]]:
    """Разбирает справочник стран; возвращает запись и все её названия для поиска.

    Формат строки: ``alpha-2|alpha-3|название EN|название RU|валюты|псевдонимы``.
    Валюты разделены запятыми, псевдонимы — точкой с запятой.
    """
    rows: list[tuple[CountryCurrency, tuple[str, ...]]] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 6:
            raise ValueError(
                f"В справочнике стран ожидалось 6 полей, получено {len(parts)}: {line!r}."
            )
        alpha2, alpha3, name_en, name_ru, currencies_text, aliases_text = parts
        if bool(alpha2) != bool(alpha3) or (
            alpha2 and not (re.fullmatch(r"[A-Z]{2}", alpha2) and re.fullmatch(r"[A-Z]{3}", alpha3))
        ):
            raise ValueError(f"Коды ISO 3166-1 указаны неверно для страны {name_en!r}.")
        if not name_en or not name_ru:
            raise ValueError(f"У страны в строке {line!r} не заполнено название.")
        currencies = tuple(code for code in currencies_text.split(",") if code)
        unknown = [code for code in currencies if code not in SUPPORTED_CURRENCIES]
        if unknown:
            raise ValueError(f"У страны {name_en!r} неизвестные коды валют: {', '.join(unknown)}.")
        names = (name_en, name_ru, *(alias for alias in aliases_text.split(";") if alias))
        rows.append((CountryCurrency(name_ru, name_en, alpha2 or None, alpha3 or None, currencies), names))
    if not rows:
        raise ValueError("Справочник стран пуст.")
    return rows


def _build_country_index(
    rows: list[tuple[CountryCurrency, tuple[str, ...]]],
) -> tuple[dict[str, CountryCurrency], dict[str, CountryCurrency]]:
    """Строит индексы «нормализованное название → страна» и «код ISO → страна»."""
    by_name: dict[str, CountryCurrency] = {}
    by_iso: dict[str, CountryCurrency] = {}
    for entry, names in rows:
        for name in names:
            key = _normalize_name(name)
            other = by_name.get(key)
            if other is not None and other is not entry:
                raise ValueError(
                    f"Название «{name}» в справочнике стран относится и к {other.country_en!r}, "
                    f"и к {entry.country_en!r}."
                )
            by_name[key] = entry
        for code in (entry.iso_alpha2, entry.iso_alpha3):
            if code is not None:
                other = by_iso.get(code)
                if other is not None and other is not entry:
                    raise ValueError(f"Код ISO {code} в справочнике стран используется дважды.")
                by_iso[code] = entry
    return by_name, by_iso


# Строка: alpha-2|alpha-3|название по-английски|название по-русски|валюты|псевдонимы.
# Валют несколько, если в стране более одной валюты является законным платёжным
# средством либо однозначного ответа нет. Простое хождение иностранной валюты
# без такого статуса страну неоднозначной не делает.
_COUNTRY_TABLE = """
# --- Европа ---
AX|ALA|Åland Islands|Аландские острова|EUR|Aland Islands;Аланды
AL|ALB|Albania|Албания|ALL|Shqiperia;Республика Албания
AD|AND|Andorra|Андорра|EUR|Principality of Andorra;Княжество Андорра
AT|AUT|Austria|Австрия|EUR|Österreich;Republic of Austria;Республика Австрия
BY|BLR|Belarus|Беларусь|BYN|Белоруссия;Republic of Belarus;Республика Беларусь
BE|BEL|Belgium|Бельгия|EUR|Kingdom of Belgium;Королевство Бельгия
BA|BIH|Bosnia and Herzegovina|Босния и Герцеговина|BAM|Bosnia;Босния;Bosnia-Herzegovina
BG|BGR|Bulgaria|Болгария|EUR|Republic of Bulgaria;Республика Болгария
HR|HRV|Croatia|Хорватия|EUR|Republic of Croatia;Hrvatska;Республика Хорватия
CZ|CZE|Czechia|Чехия|CZK|Czech Republic;Чешская Республика;Czech
DK|DNK|Denmark|Дания|DKK|Kingdom of Denmark;Danmark;Королевство Дания
EE|EST|Estonia|Эстония|EUR|Eesti;Republic of Estonia;Республика Эстония
FO|FRO|Faroe Islands|Фарерские острова|DKK|Faeroe Islands;Фарерские о-ва
FI|FIN|Finland|Финляндия|EUR|Suomi;Republic of Finland;Республика Финляндия
FR|FRA|France|Франция|EUR|French Republic;Французская Республика
DE|DEU|Germany|Германия|EUR|Deutschland;Federal Republic of Germany;ФРГ;Федеративная Республика Германия
GI|GIB|Gibraltar|Гибралтар|GIP|
GL|GRL|Greenland|Гренландия|DKK|Kalaallit Nunaat
GR|GRC|Greece|Греция|EUR|Hellas;Ellada;Hellenic Republic;Греческая Республика
GG|GGY|Guernsey|Гернси|GBP|
VA|VAT|Vatican City|Ватикан|EUR|Vatican;Holy See;Holy See (Vatican City State);Vatican City State;Святой Престол
HU|HUN|Hungary|Венгрия|HUF|Magyarország
IS|ISL|Iceland|Исландия|ISK|Republic of Iceland;Республика Исландия
IE|IRL|Ireland|Ирландия|EUR|Republic of Ireland;Eire;Éire;Республика Ирландия
IM|IMN|Isle of Man|Остров Мэн|GBP|
IT|ITA|Italy|Италия|EUR|Italia;Italian Republic;Итальянская Республика
JE|JEY|Jersey|Джерси|GBP|
LV|LVA|Latvia|Латвия|EUR|Latvija;Republic of Latvia;Республика Латвия
LI|LIE|Liechtenstein|Лихтенштейн|CHF|Principality of Liechtenstein;Княжество Лихтенштейн
LT|LTU|Lithuania|Литва|EUR|Lietuva;Republic of Lithuania;Республика Литва
LU|LUX|Luxembourg|Люксембург|EUR|Grand Duchy of Luxembourg;Великое Герцогство Люксембург
MT|MLT|Malta|Мальта|EUR|Republic of Malta;Республика Мальта
MD|MDA|Moldova|Молдова|MDL|Republic of Moldova;Республика Молдова;Moldova, Republic of
MC|MCO|Monaco|Монако|EUR|Principality of Monaco;Княжество Монако
ME|MNE|Montenegro|Черногория|EUR|Crna Gora
NL|NLD|Netherlands|Нидерланды|EUR|The Netherlands;Holland;Голландия;Kingdom of the Netherlands;Королевство Нидерландов
MK|MKD|North Macedonia|Северная Македония|MKD|Macedonia;Македония;Republic of North Macedonia;Республика Северная Македония
NO|NOR|Norway|Норвегия|NOK|Kingdom of Norway;Norge;Noreg;Королевство Норвегия
PL|POL|Poland|Польша|PLN|Republic of Poland;Polska;Республика Польша
PT|PRT|Portugal|Португалия|EUR|Portuguese Republic;Португальская Республика
RO|ROU|Romania|Румыния|RON|
RU|RUS|Russia|Россия|RUB|Russian Federation;Российская Федерация;РФ;Rossiya
SM|SMR|San Marino|Сан-Марино|EUR|Republic of San Marino;Республика Сан-Марино
SJ|SJM|Svalbard and Jan Mayen|Шпицберген и Ян-Майен|NOK|Svalbard;Шпицберген;Spitsbergen;Jan Mayen;Ян-Майен
RS|SRB|Serbia|Сербия|RSD|Republic of Serbia;Srbija;Республика Сербия
SK|SVK|Slovakia|Словакия|EUR|Slovak Republic;Словацкая Республика
SI|SVN|Slovenia|Словения|EUR|Republic of Slovenia;Slovenija;Республика Словения
ES|ESP|Spain|Испания|EUR|Kingdom of Spain;España;Королевство Испания
CH|CHE|Switzerland|Швейцария|CHF|Swiss Confederation;Швейцарская Конфедерация;Helvetia
SE|SWE|Sweden|Швеция|SEK|Kingdom of Sweden;Sverige;Королевство Швеция
UA|UKR|Ukraine|Украина|UAH|
GB|GBR|United Kingdom|Великобритания|GBP|UK;United Kingdom of Great Britain and Northern Ireland;Great Britain;Britain;England;Scotland;Wales;Northern Ireland;Соединённое Королевство;Англия;Шотландия;Уэльс;Северная Ирландия;Британия
CY|CYP|Cyprus|Кипр|EUR|Republic of Cyprus;Республика Кипр
TR|TUR|Türkiye|Турция|TRY|Turkey;Turkiye;Republic of Türkiye;Republic of Turkiye;Турецкая Республика
# --- Кавказ и Центральная Азия ---
AM|ARM|Armenia|Армения|AMD|Republic of Armenia;Hayastan;Республика Армения
AZ|AZE|Azerbaijan|Азербайджан|AZN|Republic of Azerbaijan;Азербайджанская Республика
GE|GEO|Georgia|Грузия|GEL|Sakartvelo
KZ|KAZ|Kazakhstan|Казахстан|KZT|Qazaqstan;Republic of Kazakhstan;Республика Казахстан
KG|KGZ|Kyrgyzstan|Киргизия|KGS|Kyrgyz Republic;Кыргызстан;Киргизская Республика;Кыргызская Республика
TJ|TJK|Tajikistan|Таджикистан|TJS|Republic of Tajikistan;Республика Таджикистан
TM|TKM|Turkmenistan|Туркменистан|TMT|
UZ|UZB|Uzbekistan|Узбекистан|UZS|Republic of Uzbekistan;Республика Узбекистан;Ўзбекистон
# --- Ближний Восток ---
BH|BHR|Bahrain|Бахрейн|BHD|Kingdom of Bahrain;Королевство Бахрейн
IR|IRN|Iran|Иран|IRR|Islamic Republic of Iran;Persia;Персия;Исламская Республика Иран;Iran, Islamic Republic of
IQ|IRQ|Iraq|Ирак|IQD|Republic of Iraq;Республика Ирак
IL|ISR|Israel|Израиль|ILS|State of Israel;Государство Израиль
JO|JOR|Jordan|Иордания|JOD|Hashemite Kingdom of Jordan;Иорданское Хашимитское Королевство
KW|KWT|Kuwait|Кувейт|KWD|State of Kuwait;Государство Кувейт
LB|LBN|Lebanon|Ливан|LBP|Lebanese Republic;Ливанская Республика
PS|PSE|Palestine|Палестина|ILS,JOD,EGP|State of Palestine;Palestine, State of;Palestinian Territories;Палестинская автономия;Палестинская национальная администрация;Палестинские территории
OM|OMN|Oman|Оман|OMR|Sultanate of Oman;Султанат Оман
QA|QAT|Qatar|Катар|QAR|State of Qatar;Государство Катар
SA|SAU|Saudi Arabia|Саудовская Аравия|SAR|KSA;Kingdom of Saudi Arabia;Саудия;Королевство Саудовская Аравия
SY|SYR|Syria|Сирия|SYP|Syrian Arab Republic;Сирийская Арабская Республика
AE|ARE|United Arab Emirates|ОАЭ|AED|UAE;Emirates;Объединённые Арабские Эмираты;Арабские Эмираты;Эмираты
YE|YEM|Yemen|Йемен|YER|Republic of Yemen;Йеменская Республика
# --- Азия ---
AF|AFG|Afghanistan|Афганистан|AFN|Islamic Emirate of Afghanistan;Islamic Republic of Afghanistan;Исламская Республика Афганистан
BD|BGD|Bangladesh|Бангладеш|BDT|People's Republic of Bangladesh;Народная Республика Бангладеш
BT|BTN|Bhutan|Бутан|BTN,INR|Kingdom of Bhutan;Королевство Бутан
BN|BRN|Brunei|Бруней|BND|Brunei Darussalam;Negara Brunei Darussalam
KH|KHM|Cambodia|Камбоджа|KHR|Kingdom of Cambodia;Королевство Камбоджа
CN|CHN|China|Китай|CNY|People's Republic of China;Китайская Народная Республика;КНР;PRC;Mainland China
HK|HKG|Hong Kong|Гонконг|HKD|Hong Kong SAR;Hong Kong Special Administrative Region;Сянган
IN|IND|India|Индия|INR|Republic of India;Республика Индия;Bharat
ID|IDN|Indonesia|Индонезия|IDR|Republic of Indonesia;Республика Индонезия
JP|JPN|Japan|Япония|JPY|Nippon;Nihon;State of Japan
KP|PRK|North Korea|Северная Корея|KPW|Democratic People's Republic of Korea;DPRK;КНДР;Корейская Народно-Демократическая Республика;Korea, Democratic People's Republic of
KR|KOR|South Korea|Южная Корея|KRW|Republic of Korea;Korea Republic;Республика Корея;Корейская Республика;Korea, Republic of
LA|LAO|Laos|Лаос|LAK|Lao People's Democratic Republic;Lao PDR;Лаосская Народно-Демократическая Республика
MO|MAC|Macau|Макао|MOP|Macao;Аомэнь;Macau SAR
MY|MYS|Malaysia|Малайзия|MYR|
MV|MDV|Maldives|Мальдивы|MVR|Republic of Maldives;Мальдивские Острова;Мальдивская Республика
MN|MNG|Mongolia|Монголия|MNT|
MM|MMR|Myanmar|Мьянма|MMK|Burma;Бирма;Republic of the Union of Myanmar
NP|NPL|Nepal|Непал|NPR|Federal Democratic Republic of Nepal;Федеративная Демократическая Республика Непал
PK|PAK|Pakistan|Пакистан|PKR|Islamic Republic of Pakistan;Исламская Республика Пакистан
PH|PHL|Philippines|Филиппины|PHP|The Philippines;Republic of the Philippines;Республика Филиппины
SG|SGP|Singapore|Сингапур|SGD|Republic of Singapore;Республика Сингапур
LK|LKA|Sri Lanka|Шри-Ланка|LKR|Ceylon;Цейлон;Democratic Socialist Republic of Sri Lanka
TW|TWN|Taiwan|Тайвань|TWD|Republic of China;Chinese Taipei;Taiwan, Province of China
TH|THA|Thailand|Таиланд|THB|Kingdom of Thailand;Королевство Таиланд;Siam;Сиам;Prathet Thai
TL|TLS|Timor-Leste|Восточный Тимор|USD|East Timor;Democratic Republic of Timor-Leste
VN|VNM|Vietnam|Вьетнам|VND|Viet Nam;Socialist Republic of Vietnam;Социалистическая Республика Вьетнам
# --- Африка ---
DZ|DZA|Algeria|Алжир|DZD|People's Democratic Republic of Algeria;Алжирская Народная Демократическая Республика
AO|AGO|Angola|Ангола|AOA|Republic of Angola;Республика Ангола
BJ|BEN|Benin|Бенин|XOF|Republic of Benin;Республика Бенин
BW|BWA|Botswana|Ботсвана|BWP|Republic of Botswana;Республика Ботсвана
BF|BFA|Burkina Faso|Буркина-Фасо|XOF|
BI|BDI|Burundi|Бурунди|BIF|Republic of Burundi;Республика Бурунди
CM|CMR|Cameroon|Камерун|XAF|Republic of Cameroon;Республика Камерун
CV|CPV|Cabo Verde|Кабо-Верде|CVE|Cape Verde;Republic of Cabo Verde;Острова Зелёного Мыса
CF|CAF|Central African Republic|Центральноафриканская Республика|XAF|ЦАР;CAR
TD|TCD|Chad|Чад|XAF|Republic of Chad;Республика Чад
KM|COM|Comoros|Коморы|KMF|Union of the Comoros;Коморские Острова
CG|COG|Republic of the Congo|Республика Конго|XAF|Congo Brazzaville;Congo Republic;Конго Браззавиль
CD|COD|Democratic Republic of the Congo|ДР Конго|CDF|DR Congo;DRC;Congo Kinshasa;Democratic Republic of Congo;Congo, The Democratic Republic of the;Конго Киншаса;Демократическая Республика Конго;Заир;Zaire
CI|CIV|Côte d'Ivoire|Кот-д’Ивуар|XOF|Ivory Coast;Берег Слоновой Кости;Кот-д'Ивуар
DJ|DJI|Djibouti|Джибути|DJF|Republic of Djibouti;Республика Джибути
EG|EGY|Egypt|Египет|EGP|Arab Republic of Egypt;Арабская Республика Египет;Misr
GQ|GNQ|Equatorial Guinea|Экваториальная Гвинея|XAF|Republic of Equatorial Guinea;Республика Экваториальная Гвинея
ER|ERI|Eritrea|Эритрея|ERN|State of Eritrea;Государство Эритрея
SZ|SWZ|Eswatini|Эсватини|SZL,ZAR|Swaziland;Свазиленд;Kingdom of Eswatini;Королевство Эсватини
ET|ETH|Ethiopia|Эфиопия|ETB|Federal Democratic Republic of Ethiopia;Федеративная Демократическая Республика Эфиопия
GA|GAB|Gabon|Габон|XAF|Gabonese Republic;Габонская Республика
GM|GMB|Gambia|Гамбия|GMD|The Gambia;Republic of The Gambia;Республика Гамбия
GH|GHA|Ghana|Гана|GHS|Republic of Ghana;Республика Гана
GN|GIN|Guinea|Гвинея|GNF|Republic of Guinea;Guinea Conakry;Гвинея-Конакри;Республика Гвинея
GW|GNB|Guinea-Bissau|Гвинея-Бисау|XOF|Republic of Guinea-Bissau;Республика Гвинея-Бисау
KE|KEN|Kenya|Кения|KES|Republic of Kenya;Республика Кения
LS|LSO|Lesotho|Лесото|LSL,ZAR|Kingdom of Lesotho;Королевство Лесото
LR|LBR|Liberia|Либерия|LRD|Republic of Liberia;Республика Либерия
LY|LBY|Libya|Ливия|LYD|State of Libya
MG|MDG|Madagascar|Мадагаскар|MGA|Republic of Madagascar;Малагасийская Республика
MW|MWI|Malawi|Малави|MWK|Republic of Malawi;Республика Малави
ML|MLI|Mali|Мали|XOF|Republic of Mali;Республика Мали
MR|MRT|Mauritania|Мавритания|MRU|Islamic Republic of Mauritania;Исламская Республика Мавритания
MU|MUS|Mauritius|Маврикий|MUR|Republic of Mauritius;Республика Маврикий
MA|MAR|Morocco|Марокко|MAD|Kingdom of Morocco;Королевство Марокко
MZ|MOZ|Mozambique|Мозамбик|MZN|Republic of Mozambique;Республика Мозамбик
NA|NAM|Namibia|Намибия|NAD,ZAR|Republic of Namibia;Республика Намибия
NE|NER|Niger|Нигер|XOF|Republic of the Niger;Республика Нигер
NG|NGA|Nigeria|Нигерия|NGN|Federal Republic of Nigeria;Федеративная Республика Нигерия
RW|RWA|Rwanda|Руанда|RWF|Republic of Rwanda;Республика Руанда
ST|STP|São Tomé and Príncipe|Сан-Томе и Принсипи|STN|Democratic Republic of São Tomé and Príncipe;Демократическая Республика Сан-Томе и Принсипи;Sao Tome;Сао-Томе;Сао-Томе и Принсипи
SN|SEN|Senegal|Сенегал|XOF|Republic of Senegal;Республика Сенегал
SC|SYC|Seychelles|Сейшельские Острова|SCR|Сейшелы;Republic of Seychelles;Республика Сейшельские Острова
SL|SLE|Sierra Leone|Сьерра-Леоне|SLE|Republic of Sierra Leone;Республика Сьерра-Леоне
SO|SOM|Somalia|Сомали|SOS|Federal Republic of Somalia;Федеративная Республика Сомали
ZA|ZAF|South Africa|ЮАР|ZAR|Южно-Африканская Республика;Republic of South Africa;RSA
SS|SSD|South Sudan|Южный Судан|SSP|Republic of South Sudan;Республика Южный Судан
SD|SDN|Sudan|Судан|SDG|Republic of the Sudan;Республика Судан
TZ|TZA|Tanzania|Танзания|TZS|United Republic of Tanzania;Объединённая Республика Танзания;Tanzania, United Republic of
TG|TGO|Togo|Того|XOF|Togolese Republic;Тоголезская Республика
TN|TUN|Tunisia|Тунис|TND|Tunisian Republic;Республика Тунис
UG|UGA|Uganda|Уганда|UGX|Republic of Uganda;Республика Уганда
ZM|ZMB|Zambia|Замбия|ZMW|Republic of Zambia;Республика Замбия
ZW|ZWE|Zimbabwe|Зимбабве|ZWG,USD,ZAR,GBP,AUD,BWP,CNY,INR,JPY|Republic of Zimbabwe;Республика Зимбабве
EH|ESH|Western Sahara|Западная Сахара|MAD|Sahrawi Arab Democratic Republic;Сахарская Арабская Демократическая Республика
YT|MYT|Mayotte|Майотта|EUR|
RE|REU|Réunion|Реюньон|EUR|Reunion Island
SH|SHN|Saint Helena|Остров Святой Елены|SHP|Saint Helena, Ascension and Tristan da Cunha;Святая Елена;Ascension Island;Остров Вознесения;Tristan da Cunha;Тристан-да-Кунья
# --- Северная и Центральная Америка, Карибы ---
AI|AIA|Anguilla|Ангилья|XCD|
AG|ATG|Antigua and Barbuda|Антигуа и Барбуда|XCD|Antigua;Антигуа
AW|ABW|Aruba|Аруба|AWG|
BS|BHS|Bahamas|Багамы|BSD|The Bahamas;Commonwealth of the Bahamas;Багамские Острова
BB|BRB|Barbados|Барбадос|BBD|
BZ|BLZ|Belize|Белиз|BZD|
BM|BMU|Bermuda|Бермуды|BMD|Bermuda Islands;Бермудские Острова
BQ|BES|Bonaire, Sint Eustatius and Saba|Бонэйр, Синт-Эстатиус и Саба|USD|Caribbean Netherlands;Карибские Нидерланды;Bonaire;Бонэйр;Sint Eustatius;Синт-Эстатиус;Saba;Саба
VG|VGB|British Virgin Islands|Британские Виргинские Острова|USD|BVI;Virgin Islands, British
CA|CAN|Canada|Канада|CAD|
KY|CYM|Cayman Islands|Каймановы Острова|KYD|Кайманы;Cayman
CR|CRI|Costa Rica|Коста-Рика|CRC|Republic of Costa Rica;Республика Коста-Рика
CU|CUB|Cuba|Куба|CUP|Republic of Cuba;Республика Куба
CW|CUW|Curaçao|Кюрасао|XCG|Curacao;Country of Curaçao;Государство Кюрасао
DM|DMA|Dominica|Доминика|XCD|Commonwealth of Dominica;Содружество Доминики
DO|DOM|Dominican Republic|Доминиканская Республика|DOP|Доминикана;Dominicana;Dominican Rep
SV|SLV|El Salvador|Сальвадор|USD|Republic of El Salvador;Республика Эль-Сальвадор;Эль-Сальвадор
GD|GRD|Grenada|Гренада|XCD|
GP|GLP|Guadeloupe|Гваделупа|EUR|
GT|GTM|Guatemala|Гватемала|GTQ|Republic of Guatemala;Республика Гватемала
HT|HTI|Haiti|Гаити|HTG|Republic of Haiti;Республика Гаити
HN|HND|Honduras|Гондурас|HNL|Republic of Honduras;Республика Гондурас
JM|JAM|Jamaica|Ямайка|JMD|
MQ|MTQ|Martinique|Мартиника|EUR|
MX|MEX|Mexico|Мексика|MXN|Mexican United States;Мексиканские Соединённые Штаты
MS|MSR|Montserrat|Монтсеррат|XCD|
NI|NIC|Nicaragua|Никарагуа|NIO|Republic of Nicaragua;Республика Никарагуа
PA|PAN|Panama|Панама|PAB,USD|Republic of Panama;Республика Панама
PM|SPM|Saint Pierre and Miquelon|Сен-Пьер и Микелон|EUR|
PR|PRI|Puerto Rico|Пуэрто-Рико|USD|
BL|BLM|Saint Barthélemy|Сен-Бартелеми|EUR|Saint Barthelemy;St Barts;Saint Barths;Сен-Барт
KN|KNA|Saint Kitts and Nevis|Сент-Китс и Невис|XCD|St Kitts and Nevis;St Kitts;Federation of Saint Kitts and Nevis;Сент-Киттс и Невис
LC|LCA|Saint Lucia|Сент-Люсия|XCD|St Lucia
MF|MAF|Saint Martin|Сен-Мартен|EUR|Saint Martin (French part);Сент-Мартен;Collectivity of Saint Martin;St Martin;Сен-Мартен (французская часть)
SX|SXM|Sint Maarten|Синт-Мартен|XCG|Sint Maarten (Dutch part);Сен-Мартен (нидерландская часть);Голландский Сен-Мартен
VC|VCT|Saint Vincent and the Grenadines|Сент-Винсент и Гренадины|XCD|St Vincent;St Vincent and the Grenadines
TC|TCA|Turks and Caicos Islands|Тёркс и Кайкос|USD|Turks and Caicos;Turks & Caicos;Теркс и Кайкос
TT|TTO|Trinidad and Tobago|Тринидад и Тобаго|TTD|Trinidad;Republic of Trinidad and Tobago;Республика Тринидад и Тобаго
US|USA|United States|США|USD|United States of America;America;Америка;Соединённые Штаты;Соединённые Штаты Америки;USA;US;U.S.A.
UM|UMI|United States Minor Outlying Islands|Малые удалённые острова США|USD|
VI|VIR|United States Virgin Islands|Американские Виргинские Острова|USD|US Virgin Islands;Virgin Islands US;Виргинские Острова США;USVI;Virgin Islands, U.S.
# --- Южная Америка ---
AR|ARG|Argentina|Аргентина|ARS|Argentine Republic;Аргентинская Республика
BO|BOL|Bolivia|Боливия|BOB|Plurinational State of Bolivia;Многонациональное Государство Боливия;Bolivia, Plurinational State of
BR|BRA|Brazil|Бразилия|BRL|Federative Republic of Brazil;Федеративная Республика Бразилия
CL|CHL|Chile|Чили|CLP|Republic of Chile;Республика Чили
CO|COL|Colombia|Колумбия|COP|Republic of Colombia;Республика Колумбия
EC|ECU|Ecuador|Эквадор|USD|Republic of Ecuador;Республика Эквадор
FK|FLK|Falkland Islands|Фолклендские острова|FKP|Falkland Islands (Malvinas);Islas Malvinas;Мальвинские острова;Фолкленды
GF|GUF|French Guiana|Французская Гвиана|EUR|
GY|GUY|Guyana|Гайана|GYD|Co-operative Republic of Guyana;Кооперативная Республика Гайана
PE|PER|Peru|Перу|PEN|Republic of Peru;Республика Перу
PY|PRY|Paraguay|Парагвай|PYG|Republic of Paraguay;Республика Парагвай
SR|SUR|Suriname|Суринам|SRD|Republic of Suriname;Республика Суринам
UY|URY|Uruguay|Уругвай|UYU|Oriental Republic of Uruguay;Восточная Республика Уругвай
VE|VEN|Venezuela|Венесуэла|VES|Bolivarian Republic of Venezuela;Боливарианская Республика Венесуэла;Venezuela, Bolivarian Republic of
# --- Океания ---
AS|ASM|American Samoa|Американское Самоа|USD|Eastern Samoa;Восточное Самоа
AU|AUS|Australia|Австралия|AUD|Commonwealth of Australia
CC|CCK|Cocos (Keeling) Islands|Кокосовые острова|AUD|Cocos Islands;Keeling Islands;Кокосовые (Килинг) острова
CK|COK|Cook Islands|Острова Кука|NZD|
CX|CXR|Christmas Island|Остров Рождества|AUD|
FJ|FJI|Fiji|Фиджи|FJD|Republic of Fiji;Республика Фиджи
FM|FSM|Micronesia|Микронезия|USD|Federated States of Micronesia;Micronesia, Federated States of
GU|GUM|Guam|Гуам|USD|
KI|KIR|Kiribati|Кирибати|AUD|Republic of Kiribati;Республика Кирибати
MH|MHL|Marshall Islands|Маршалловы Острова|USD|Republic of the Marshall Islands;Республика Маршалловы Острова
MP|MNP|Northern Mariana Islands|Северные Марианские Острова|USD|Northern Marianas;Commonwealth of the Northern Mariana Islands;Сайпан;Saipan
NC|NCL|New Caledonia|Новая Каледония|XPF|
NF|NFK|Norfolk Island|Остров Норфолк|AUD|
NR|NRU|Nauru|Науру|AUD|Republic of Nauru;Республика Науру
NU|NIU|Niue|Ниуэ|NZD|
NZ|NZL|New Zealand|Новая Зеландия|NZD|Aotearoa
PF|PYF|French Polynesia|Французская Полинезия|XPF|Таити;Tahiti
PG|PNG|Papua New Guinea|Папуа — Новая Гвинея|PGK|
PN|PCN|Pitcairn Islands|Острова Питкэрн|NZD|Pitcairn;Питкэрн
PW|PLW|Palau|Палау|USD|Republic of Palau;Belau;Республика Палау
SB|SLB|Solomon Islands|Соломоновы Острова|SBD|
TK|TKL|Tokelau|Токелау|NZD|
TO|TON|Tonga|Тонга|TOP|Kingdom of Tonga;Королевство Тонга
TV|TUV|Tuvalu|Тувалу|AUD|
VU|VUT|Vanuatu|Вануату|VUV|Republic of Vanuatu;Республика Вануату
WF|WLF|Wallis and Futuna|Уоллис и Футуна|XPF|Wallis and Futuna Islands;Территория островов Уоллис и Футуна
WS|WSM|Samoa|Самоа|WST|Independent State of Samoa;Western Samoa;Западное Самоа
# --- Антарктика и отдалённые территории ---
AQ|ATA|Antarctica|Антарктида||
BV|BVT|Bouvet Island|Остров Буве|NOK|
HM|HMD|Heard Island and McDonald Islands|Остров Херд и острова Макдональд|AUD|Heard Island;Остров Херд
GS|SGS|South Georgia and the South Sandwich Islands|Южная Георгия и Южные Сандвичевы Острова|GBP|South Georgia;Южная Георгия
TF|ATF|French Southern Territories|Французские Южные территории|EUR|French Southern and Antarctic Lands;Французские Южные и Антарктические территории
# Доллар США используется де-факто, фунт стерлингов — официальная валюта де-юре.
IO|IOT|British Indian Ocean Territory|Британская территория в Индийском океане|USD,GBP|BIOT;Chagos Archipelago;Diego Garcia;Диего-Гарсия;Чагос
# --- Территории без официального кода ISO 3166-1 (указаны по фактически используемой валюте) ---
||Kosovo|Косово|EUR|XK;Republic of Kosovo;Республика Косово
||Northern Cyprus|Северный Кипр|TRY|North Cyprus;Turkish Republic of Northern Cyprus;TRNC
||Abkhazia|Абхазия|RUB|Apsny;Republic of Abkhazia;Республика Абхазия
"""

_COUNTRY_INDEX, _COUNTRY_BY_ISO = _build_country_index(_parse_country_table(_COUNTRY_TABLE))


def get_currency_by_country(country: str) -> CountryCurrency:
    """Определяет валюту страны по локальному справочнику, без обращения к API.

    Распознаются русские и английские названия, основные альтернативные названия
    и коды ISO 3166-1 (alpha-2 и alpha-3). Модуль ничего не угадывает: если в стране
    несколько валют либо однозначного соответствия нет, возвращается запись с
    ``is_ambiguous = True`` и списком кандидатов — выбор остаётся за пользователем.

    Args:
        country: Название страны или код ISO 3166-1 (регистр не важен).

    Returns:
        CountryCurrency: Найденная страна с валютой (валютами).

    Raises:
        UnknownCountryError: Страна не задана или отсутствует в справочнике.
    """
    if not isinstance(country, str) or not country.strip():
        raise UnknownCountryError("Название страны не задано.")
    query = country.strip()
    if _ISO_COUNTRY_CODE_RE.fullmatch(query):
        found = _COUNTRY_BY_ISO.get(query.upper())
        if found is not None:
            return found
    found = _COUNTRY_INDEX.get(_normalize_name(query))
    if found is None:
        raise UnknownCountryError(
            f"Страна «{country}» не найдена в справочнике. Укажите название страны "
            "или её код ISO 3166, либо введите код валюты напрямую (например USD)."
        )
    return found


# --------------------------------------------------------------------------- #
#  Внутренний слой HTTP
# --------------------------------------------------------------------------- #

_DOTENV_PATH = Path(__file__).resolve().with_name(".env")
_HTTP_HEADERS = {"Accept": "application/json", "User-Agent": "travel-wallet-bot/current_api"}

# Временные ошибки шлюза, при которых запрос повторяется.
_RETRYABLE_HTTP_STATUSES = frozenset({502, 503, 504, 520, 521, 522, 523, 524})

# Типы ошибок из документации API (поле error.type).
_AUTH_ERROR_TYPES = frozenset(
    {"invalid_access_key", "missing_access_key", "inactive_user", "account_on_hold"}
)
_PLAN_ERROR_TYPES = frozenset(
    {
        "function_access_restricted",
        "https_access_restricted",
        "spread_access_restricted",
        "source_currency_access_restricted",
        "api_access_blocked",
    }
)
_RATE_LIMIT_TYPES = frozenset(
    {"usage_limit_reached", "daily_usage_limit_reached", "fair_use_limit_reached", "rate_limit_reached"}
)
# invalid_from_currency и invalid_to_currency описаны в текущей спецификации,
# остальные два названия — из более ранних версий документации.
_CURRENCY_ERROR_TYPES = frozenset(
    {"invalid_from_currency", "invalid_to_currency", "invalid_currency_codes", "no_results_available"}
)
_AMOUNT_ERROR_TYPES = frozenset({"invalid_conversion_amount", "invalid_amount"})


@dataclass(frozen=True)
class _Quote:
    """Разобранный ответ /convert: курс, результат конвертации и время курса."""

    rate: Decimal
    api_result: Decimal
    timestamp: int | None


def _get_api_key() -> str:
    """Возвращает API-ключ из окружения, при необходимости подгружая ``.env``."""
    key = os.environ.get(API_KEY_ENV_VAR, "").strip()
    if not key:
        load_dotenv(_DOTENV_PATH, override=False)
        key = os.environ.get(API_KEY_ENV_VAR, "").strip()
    if not key:
        raise MissingAPIKeyError(
            "API-ключ не задан: не найдена переменная окружения "
            f"{API_KEY_ENV_VAR} (и файл .env рядом с current_api.py)."
        )
    return key


def _redact(text: str, secret: str) -> str:
    """Затирает ключ, если сервер по какой-то причине вернул его в своём сообщении."""
    return text.replace(secret, "***") if secret else text


def _parse_amount(amount: AmountInput) -> Decimal:
    """Приводит сумму к положительному конечному ``Decimal`` из допустимого диапазона."""
    if isinstance(amount, bool) or not isinstance(amount, (int, float, str, Decimal)):
        raise InvalidAmountError(
            f"Сумма должна быть числом (int, float, str или Decimal), получен {type(amount).__name__}."
        )
    if isinstance(amount, Decimal):
        value = amount
    elif isinstance(amount, int):
        value = Decimal(amount)
    elif isinstance(amount, float):
        # repr даёт кратчайшую десятичную запись, которая загружается обратно в тот же
        # float, поэтому 10.5 превращается ровно в Decimal('10.5'), без двоичного «хвоста».
        value = Decimal(repr(amount))
    else:
        text = "".join(amount.split())
        if "," in text and "." not in text:
            text = text.replace(",", ".")
        try:
            value = Decimal(text)
        except InvalidOperation:
            raise InvalidAmountError(f"Не удалось разобрать сумму «{amount}».") from None
    if not value.is_finite():
        raise InvalidAmountError(f"Сумма должна быть конечным числом, получено «{value}».")
    if value <= 0:
        raise InvalidAmountError(f"Сумма должна быть положительной, получено «{value}».")
    if value < MIN_AMOUNT or value > MAX_AMOUNT:
        raise InvalidAmountError(
            f"Сумма {value} вне допустимого диапазона — от {MIN_AMOUNT} до {MAX_AMOUNT}."
        )
    return value


def _format_amount(value: Decimal) -> str:
    """Записывает сумму для запроса без экспоненты: Decimal('1E+2') → '100'."""
    return format(value, "f")


def _to_decimal(value: Any) -> Decimal | None:
    """Преобразует значение из ответа API в конечный ``Decimal`` либо ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        if isinstance(value, Decimal):
            number = value
        elif isinstance(value, int):
            number = Decimal(value)
        elif isinstance(value, float):
            number = Decimal(repr(value))
        elif isinstance(value, str):
            number = Decimal(value.strip())
        else:
            return None
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


def _to_int(value: Any) -> int | str | None:
    """Возвращает код ошибки как число; если это не число — как строку или ``None``."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, Decimal) and value == value.to_integral_value():
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        return int(text) if re.fullmatch(r"-?\d+", text) else (text or None)
    return None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _send_request(params: dict[str, str]) -> requests.Response:
    """Выполняет GET-запрос с ограниченным числом повторов при временных сбоях."""
    for attempt in range(1, MAX_RETRIES + 2):
        error: APIError | None
        try:
            response = requests.get(
                CONVERT_URL, params=params, headers=_HTTP_HEADERS, timeout=REQUEST_TIMEOUT
            )
        except requests.Timeout as exc:
            error = APITimeoutError(
                f"API exchangerate.host не ответил за {REQUEST_TIMEOUT[1]} с ({type(exc).__name__})."
            )
        except requests.ConnectionError as exc:
            error = NetworkError(
                f"Не удалось соединиться с API exchangerate.host ({type(exc).__name__})."
            )
        except requests.RequestException as exc:
            # Не сетевой сбой (например, ошибка в URL) — повторять бессмысленно.
            # `from None`: исключение requests содержит URL запроса, а в нём — access_key.
            raise NetworkError(
                f"Запрос к API exchangerate.host не выполнен ({type(exc).__name__})."
            ) from None
        else:
            if response.status_code not in _RETRYABLE_HTTP_STATUSES:
                return response
            logger.warning("API exchangerate.host вернул HTTP %s.", response.status_code)
            if attempt > MAX_RETRIES:
                return response
            error = None

        if error is not None:
            if attempt > MAX_RETRIES:
                # `from None` — чтобы traceback с URL запроса (и ключом) не попал в логи.
                raise error from None
            logger.warning("%s Повторная попытка %d из %d.", error, attempt + 1, MAX_RETRIES + 1)
        time.sleep(RETRY_BACKOFF_SECONDS * 2 ** (attempt - 1))
    raise AssertionError("Недостижимая точка: цикл повторов всегда заканчивается возвратом или ошибкой.")


def _decode_json(response: requests.Response) -> Any:
    """Разбирает тело ответа; вещественные числа попадают сразу в ``Decimal``."""
    try:
        return response.json(parse_float=Decimal)
    except ValueError:
        logger.error(
            "API exchangerate.host вернул ответ не в формате JSON (HTTP %s).", response.status_code
        )
        raise APIError(
            f"API exchangerate.host вернул некорректный JSON (HTTP {response.status_code})."
        ) from None


def _raise_api_error(
    payload: Mapping[str, Any],
    http_status: int,
    api_key: str,
    from_currency: str | None,
    to_currency: str | None,
) -> NoReturn:
    """Превращает ошибочный ответ API в исключение нужного типа."""
    error = payload.get("error")
    error = error if isinstance(error, Mapping) else {}
    error_type = str(error.get("type") or "").strip() or None
    error_code = _to_int(error.get("code"))
    info = _redact(str(error.get("info") or ""), api_key).strip()

    code_text = error_code if error_code is not None else "-"
    message = f"API exchangerate.host вернул ошибку (HTTP {http_status}, type={error_type or '-'}, code={code_text})"
    if info:
        message += f": {info}"
    attributes: dict[str, Any] = {
        "http_status": http_status,
        "error_type": error_type,
        "error_code": error_code,
    }

    exception: APIError
    if error_type == "invalid_from_currency":
        exception = CurrencyNotSupportedError(message, currency=from_currency, **attributes)
    elif error_type == "invalid_to_currency":
        exception = CurrencyNotSupportedError(message, currency=to_currency, **attributes)
    elif error_type in _CURRENCY_ERROR_TYPES:
        exception = CurrencyNotSupportedError(message, **attributes)
    elif error_type in _AMOUNT_ERROR_TYPES:
        exception = InvalidAmountError(message, **attributes)
    elif error_type in _AUTH_ERROR_TYPES or http_status == 401:
        exception = AuthenticationError(message, **attributes)
    elif error_type in _PLAN_ERROR_TYPES or http_status == 403:
        if error_type == "function_access_restricted":
            message += _PLAN_HINT
            exception = PlanRestrictedError(message, **attributes)
        else:
            exception = PlanRestrictedError(message, **attributes)
    elif error_type in _RATE_LIMIT_TYPES or http_status == 429:
        exception = RateLimitError(message, **attributes)
    else:
        exception = APIError(message, **attributes)
    logger.error(message)
    raise exception


def _request_convert(amount: Decimal, from_currency: str, to_currency: str) -> dict[str, Any]:
    """Выполняет запрос к /convert и возвращает тело успешного ответа."""
    api_key = _get_api_key()
    params = {
        "access_key": api_key,
        "from": from_currency,
        "to": to_currency,
        "amount": _format_amount(amount),
    }
    response = _send_request(params)
    payload = _decode_json(response)
    if not isinstance(payload, dict):
        raise APIError(
            f"Ответ API exchangerate.host не является JSON-объектом (HTTP {response.status_code})."
        )
    if not 200 <= response.status_code < 300 or payload.get("success") is not True:
        error = payload.get("error")
        if not isinstance(error, Mapping) or not error:
            logger.error(
                "API exchangerate.host не подтвердил успех операции (HTTP %s, success=%r).",
                response.status_code,
                payload.get("success"),
            )
            raise APIError(
                "API exchangerate.host не подтвердил успех операции "
                f"(HTTP {response.status_code}, success={payload.get('success')!r})."
            )
        _raise_api_error(payload, response.status_code, api_key, from_currency, to_currency)
    return payload


def _fetch_quote(amount: Decimal, from_currency: str, to_currency: str) -> _Quote:
    """Выполняет запрос /convert и разбирает ответ API."""
    payload = _request_convert(amount, from_currency, to_currency)
    info = payload.get("info")
    info = info if isinstance(info, dict) else {}

    result = _to_decimal(payload.get("result"))
    if result is None:
        result = _to_decimal(payload.get("conversion_result"))
    if result is None:
        raise APIError("В ответе API отсутствует корректный результат конвертации (result).")
    if result <= 0:
        raise APIError(f"API вернул неположительный результат конвертации ({result}).")

    rate = _to_decimal(info.get("quote"))
    if rate is None and "quote" not in info:
        rate = _to_decimal(info.get("rate"))  # название поля курса в ранних версиях API
    if rate is not None and rate <= 0:
        raise APIError(f"API вернул неположительный курс ({rate}).")
    if rate is None:
        if "quote" in info or "rate" in info:
            raise APIError("API вернул некорректный курс (info.quote).")
        rate = result / amount

    raw_timestamp = info.get("timestamp")
    timestamp: int | None = None
    if isinstance(raw_timestamp, (int, str, Decimal)) and not isinstance(raw_timestamp, bool):
        try:
            timestamp = int(raw_timestamp)
        except ValueError:
            timestamp = None
    return _Quote(rate=rate, api_result=result, timestamp=timestamp)


# --------------------------------------------------------------------------- #
#  Публичные функции
# --------------------------------------------------------------------------- #


def get_exchange_rate(from_currency: str, to_currency: str) -> ExchangeRate:
    """Возвращает курс между двумя валютами через ``/convert`` (запрос с amount=1).

    Args:
        from_currency: Код исходной валюты (три латинские буквы, регистр не важен).
        to_currency: Код целевой валюты.

    Returns:
        ExchangeRate: Курс — точный ``Decimal`` из поля ``info.quote`` ответа API —
        плюс время курса по данным API (если оно есть в ответе) и время получения.

    Raises:
        InvalidCurrencyError: Некорректный формат кода или код отсутствует в справочнике.
        MissingAPIKeyError: Ключ не задан.
        AuthenticationError: API отклонил ключ.
        PlanRestrictedError: Тариф не поддерживает ``/convert``.
        RateLimitError: Исчерпан лимит запросов.
        CurrencyNotSupportedError: API не поддерживает одну из валют.
        NetworkError: Не удалось соединиться с сервером.
        APITimeoutError: Превышено время ожидания.
        APIError: Некорректный или неполный ответ API, ошибка на стороне сервера.
    """
    source = validate_currency(from_currency)
    target = validate_currency(to_currency)
    quote = _fetch_quote(Decimal(1), source, target)
    return ExchangeRate(
        from_currency=source,
        to_currency=target,
        rate=quote.rate,
        timestamp=quote.timestamp,
        retrieved_at=_utc_now(),
        source=CONVERT_URL,
    )


def convert_currency(amount: AmountInput, from_currency: str, to_currency: str) -> ConversionResult:
    """Конвертирует сумму из одной валюты в другую через ``/convert``.

    Целевая сумма берётся из поля ``result`` ответа API и не округляется — окончательное
    округление делает финансовый модуль приложения. Сервер вычисляет результат по
    внутреннему курсу повышенной точности, а поле ``info.quote`` отдаёт округлённым,
    поэтому модуль не пересчитывает сумму сам: локальное произведение уступало бы
    ответу сервера в точности (в проверенном ответе ``10.50 * 0.93374 = 9.80427``
    против ``result = 9.804273``).

    Args:
        amount: Сумма — ``int``, ``float``, ``str`` или ``Decimal``; должна быть
            положительной, конечной и лежать в пределах от :data:`MIN_AMOUNT`
            до :data:`MAX_AMOUNT`. В строке принимается запятая как разделитель.
        from_currency: Код исходной валюты.
        to_currency: Код целевой валюты.

    Returns:
        ConversionResult: Исходная сумма и валюта, целевая сумма и валюта,
        использованный курс и время его получения.

    Raises:
        InvalidAmountError: Сумма нулевая, отрицательная, не число или вне диапазона.
        InvalidCurrencyError: Некорректный формат кода или код отсутствует в справочнике.
        MissingAPIKeyError: Ключ не задан.
        AuthenticationError: API отклонил ключ.
        PlanRestrictedError: Тариф не поддерживает ``/convert``.
        RateLimitError: Исчерпан лимит запросов.
        CurrencyNotSupportedError: API не поддерживает одну из валют.
        NetworkError: Не удалось соединиться с сервером.
        APITimeoutError: Превышено время ожидания.
        APIError: Некорректный или неполный ответ API, ошибка на стороне сервера.
    """
    value = _parse_amount(amount)
    source = validate_currency(from_currency)
    target = validate_currency(to_currency)
    quote = _fetch_quote(value, source, target)
    return ConversionResult(
        original_amount=value,
        from_currency=source,
        converted_amount=quote.api_result,
        to_currency=target,
        rate=quote.rate,
        timestamp=quote.timestamp,
        retrieved_at=_utc_now(),
        source=CONVERT_URL,
    )


def is_currency_supported(currency: str, *, against: str = "USD") -> bool:
    """Проверяет реальным запросом конвертации, поддерживает ли API данную валюту.

    Отправляет ``/convert`` с amount=1 от ``currency`` к ``against``. Это расходует
    один запрос квоты. Другие сбои (авторизация, тариф, сеть) не являются ответом
    на вопрос «поддерживается ли валюта», поэтому пробрасываются дальше.

    Args:
        currency: Код проверяемой валюты.
        against: Валюта, в которую конвертируется 1 единица ``currency``;
            по умолчанию ``'USD'``.

    Returns:
        ``True``, если API выполнил конвертацию; ``False``, только если API сообщил,
        что проверяемая валюта ему неизвестна.

    Raises:
        InvalidCurrencyError: Некорректный формат кода или код отсутствует в справочнике.
        MissingAPIKeyError: Ключ не задан.
        AuthenticationError: API отклонил ключ.
        PlanRestrictedError: Тариф не поддерживает ``/convert``.
        RateLimitError: Исчерпан лимит запросов.
        NetworkError: Не удалось соединиться с сервером.
        APITimeoutError: Превышено время ожидания.
        APIError: Некорректный или неполный ответ API, ошибка на стороне сервера.
    """
    code = validate_currency(currency)
    base = validate_currency(against)
    try:
        _fetch_quote(Decimal(1), code, base)
    except CurrencyNotSupportedError as exc:
        logger.info("Валюта %s не поддерживается API (type=%s).", code, exc.error_type)
        return False
    return True
