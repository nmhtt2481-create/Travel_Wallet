"""Деньги без ``float``: минорные единицы, округление, разбор и форматирование.

Все суммы хранятся целыми числами в минорных единицах валюты (копейки, центы,
фены). Число знаков после запятой берётся из справочника валют: у иены и вона
дробной части нет, у динара Бахрейна и ещё шести валют — три знака.
Промежуточные вычисления идут в ``Decimal``; округляется только конечная
сумма, по правилу Half-Up.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

import current_api

# Валюты без дробной части (ISO 4217, minor unit = 0).
ZERO_DECIMAL_CURRENCIES = frozenset({
    "BIF", "CLP", "DJF", "GNF", "ISK", "JPY", "KMF", "KRW", "PYG", "RWF",
    "UGX", "VND", "VUV", "XAF", "XOF", "XPF",
})
# Валюты с тремя знаками после запятой (ISO 4217, minor unit = 3).
THREE_DECIMAL_CURRENCIES = frozenset({"BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"})
DEFAULT_EXPONENT = 2

MAX_INPUT_DIGITS = 15
MAX_INPUT_DECIMALS = 10
#: Показ курса: не меньше стольких знаков после запятой, но столько, чтобы сохранились
#: значащие цифры и маленький курс не превращался в ноль.
RATE_MIN_PLACES = 8
RATE_SIGNIFICANT_DIGITS = 8

#: Верхняя граница курса: вместе с пределом суммы произведение не выходит за точность Decimal.
MAX_RATE = Decimal(10) ** 9

#: Слова-коды валют, которые принимаются строчными буквами. Остальные коды нужно писать
#: заглавными, иначе «3 cup of coffee» превращается в расход в кубинских песо.
LOWER_CASE_CURRENCIES = frozenset({
    "usd", "eur", "cny", "rub", "gbp", "chf", "jpy", "aed", "thb", "vnd", "gel", "amd", "kzt", "uah",
    "pln", "czk", "sek", "nok", "dkk", "inr", "idr", "krw", "myr", "sgd", "hkd", "aud", "cad", "nzd",
    "mxn", "brl", "zar", "ils", "mad", "egp", "ron", "huf", "rsd",
})

MAX_COMMENT_LENGTH = 100

NBSP = "\u00a0"
MINUS = "\u2212"


class MoneyInputError(ValueError):
    """Пользовательский ввод суммы или курса некорректен; текст можно показать пользователю."""


# --- Единицы и округление --------------------------------------------------- #
def exponent(currency: str) -> int:
    """Число знаков после запятой у валюты."""
    code = currency.strip().upper()
    if code in ZERO_DECIMAL_CURRENCIES:
        return 0
    if code in THREE_DECIMAL_CURRENCIES:
        return 3
    return DEFAULT_EXPONENT


def minor_unit(currency: str) -> Decimal:
    """Минорная единица валюты: ``0.01``, ``0.001`` или ``1``."""
    return Decimal(1).scaleb(-exponent(currency))


def to_minor(amount: Decimal, currency: str) -> int:
    """Сумма в минорных единицах; дробная часть короче минорной единицы округляется Half-Up."""
    scaled = amount.scaleb(exponent(currency))
    return int(scaled.to_integral_value(rounding=ROUND_HALF_UP))


def from_minor(minor: int, currency: str) -> Decimal:
    return Decimal(minor).scaleb(-exponent(currency))


def fits_precision(amount: Decimal, currency: str) -> bool:
    """``True``, если сумма записана точно в минорных единицах валюты (без потери знаков)."""
    return amount == amount.quantize(minor_unit(currency))


def convert_minor(amount_minor: int, from_currency: str, to_currency: str, rate: Decimal) -> int:
    """Переводит сумму по курсу и округляет до минорной единицы целевой валюты.

    ``rate`` — сколько единиц ``to_currency`` дают за 1 единицу ``from_currency``.
    """
    if rate <= 0:
        raise ValueError("Курс должен быть положительным числом.")
    shift = Decimal(1).scaleb(exponent(to_currency) - exponent(from_currency))
    try:
        return int((Decimal(amount_minor) * rate * shift).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        raise MoneyInputError("Слишком большая сумма или курс для точного расчёта.") from None


# --- Форматирование --------------------------------------------------------- #
def _group(digits: str) -> str:
    return f"{int(digits):,}".replace(",", NBSP)


def _split(value: Decimal) -> tuple[bool, str, str]:
    """Знак, целая часть и дробная часть без лишних нулей."""
    text = format(value, "f")
    negative = text.startswith("-")
    if negative:
        text = text[1:]
    if "." in text:
        whole, fraction = text.split(".")
        fraction = fraction.rstrip("0")
    else:
        whole, fraction = text, ""
    return negative, whole, fraction


def format_decimal(value: Decimal) -> str:
    """``1280.5`` → ``1 280,5``; ``12.80`` → ``12,8``."""
    negative, whole, fraction = _split(value)
    text = _group(whole) + ("," + fraction if fraction else "")
    return (MINUS if negative else "") + text


def format_money(minor: int, currency: str, *, code: bool = True) -> str:
    """``128050`` RUB → ``1 280,5 RUB``; нулевая дробная часть не выводится."""
    exp = exponent(currency)
    units, fraction_digits = divmod(abs(minor), 10 ** exp)
    text = _group(str(units))
    if exp and fraction_digits:
        text += "," + f"{fraction_digits:0{exp}d}".rstrip("0")
    if code:
        text += f" {currency}"
    return (MINUS if minor < 0 else "") + text


def format_rate(rate: Decimal) -> str:
    """Курс для отображения: не меньше :data:`RATE_MIN_PLACES` знаков после запятой и без потери
    значащих цифр; лишние нули отбрасываются (``12,8017667``, ``0,0000000001``)."""
    places = max(RATE_MIN_PLACES, RATE_SIGNIFICANT_DIGITS - 1 - rate.adjusted())
    quantum = Decimal(1).scaleb(-places)
    return format_decimal(rate.quantize(quantum, rounding=ROUND_HALF_UP))


# --- Разбор пользовательского ввода ----------------------------------------- #
_NUMBER_RE = re.compile(rf"\d{{1,{MAX_INPUT_DIGITS}}}(?:\.\d{{1,{MAX_INPUT_DECIMALS}}})?$")
_SPACES_RE = re.compile(r"[\s\u00a0\u202f\u2009\u200a]+")
# Число в начале сообщения: подряд идущие цифры, пробелы, точки и запятые; дальше — остаток.
_LEADING_NUMBER_RE = re.compile(r"\s*(\d[\d\s.,]*)(.*)$", re.DOTALL)
# Слово-код валюты в начале остатка и остальной текст.
_CURRENCY_TOKEN_RE = re.compile(r"([A-Za-z]{3})(?:\s+(.*))?$", re.DOTALL)
_GLUED_WORD_RE = re.compile(r"[A-Za-z]+")
_SEPARATORS = ".,;:-–—"


def parse_number(text: str) -> Decimal | None:
    """Разбирает неотрицательное число: ``12.50``, ``12,50``, ``100 000,50``.

    Отрицательные числа, ноль в начале записи с ведущими знаками, экспонента
    и всё, что не является числом, дают ``None``.
    """
    cleaned = _SPACES_RE.sub("", text.strip())
    if not cleaned or not cleaned[0].isdigit():
        return None
    if "." in cleaned and "," in cleaned:
        # Два разных разделителя: последний — десятичный, прочие разбивают разряды.
        decimal_mark = "." if cleaned.rfind(".") > cleaned.rfind(",") else ","
        cleaned = cleaned.replace("," if decimal_mark == "." else ".", "")
    cleaned = cleaned.replace(",", ".")
    if not _NUMBER_RE.fullmatch(cleaned):
        return None
    return Decimal(cleaned)


def _places_label(places: int) -> str:
    if places == 0:
        return "Валюта {} не имеет дробной части — укажите целое число."
    word = "знака" if places == 1 else "знаков"
    return f"У валюты {{}} не больше {places} {word} после запятой."


def parse_amount(text: str, currency: str) -> int:
    """Сумма из сообщения пользователя в минорных единицах валюты.

    Отрицательные и нулевые значения, нечисловой ввод и лишние знаки после
    запятой отклоняются с :class:`MoneyInputError`.
    """
    value = parse_number(text)
    if value is None:
        raise MoneyInputError("Не понял сумму. Отправьте число, например 100 или 12,50.")
    if value <= 0:
        raise MoneyInputError("Сумма должна быть больше нуля.")
    if not fits_precision(value, currency):
        raise MoneyInputError(_places_label(exponent(currency)).format(currency))
    return to_minor(value, currency)


def parse_rate(text: str) -> Decimal:
    """Положительный курс из сообщения пользователя."""
    value = parse_number(text)
    if value is None:
        raise MoneyInputError("Не понял курс. Отправьте число, например 12,8.")
    if value <= 0:
        raise MoneyInputError("Курс должен быть больше нуля.")
    if value > MAX_RATE:
        raise MoneyInputError("Курс слишком велик — проверьте число.")
    return value


def clean_text(text: str | None, limit: int) -> str | None:
    """Сворачивает пробелы, убирает невидимые символы и обрезает текст названия или комментария."""
    if text is None:
        return None
    visible = "".join(char for char in text if unicodedata.category(char) != "Cf")
    collapsed = _SPACES_RE.sub(" ", visible).strip()
    if not collapsed:
        return None
    return collapsed[:limit]


@dataclass(frozen=True)
class ExpenseInput:
    """Распознанное сообщение о расходе: сумма, необязательная валюта и комментарий."""

    amount: Decimal
    currency: str | None
    comment: str | None


def _currency_code(token: str) -> str | None:
    """Код валюты, если слово написано как код.

    Заглавными принимается любая поддерживаемая валюта (``USD``), строчными — только
    распространённая (``usd``): у случайного слова вроде «cup» есть код валюты.
    """
    if token.isupper() and token in current_api.SUPPORTED_CURRENCIES:
        return token
    if token.islower() and token in LOWER_CASE_CURRENCIES:
        return token.upper()
    return None


def parse_expense_input(text: str) -> ExpenseInput | None:
    """Разбирает сообщение о расходе: ``100``, ``100 Обед``, ``100 USD Обед в кафе``, ``12.50USD``.

    Число должно стоять в начале; код известной валюты сразу после него задаёт
    валюту расхода, остальное — комментарий. Число, слитое с другим словом
    («1e5», «100abc»), не распознаётся: иначе оно превратилось бы в расход «1».
    """
    match = _LEADING_NUMBER_RE.match(text)
    if match is None:
        return None
    raw, tail = match.group(1), match.group(2)
    number_text = raw.rstrip(" .,")
    value = parse_number(number_text)
    if value is None:
        return None
    rest = (raw[len(number_text):] + tail).lstrip(_SEPARATORS).strip()
    currency: str | None = None
    word = _GLUED_WORD_RE.match(tail) if number_text == raw else None
    if word is not None:
        currency = _currency_code(word.group(0))
        if currency is None:
            return None
        rest = tail[word.end():].lstrip(_SEPARATORS).strip()
    else:
        code = _CURRENCY_TOKEN_RE.match(rest)
        if code:
            currency = _currency_code(code.group(1))
            if currency:
                rest = (code.group(2) or "").strip()
    return ExpenseInput(value, currency, clean_text(rest, MAX_COMMENT_LENGTH))


# --- Справочные названия ---------------------------------------------------- #
def currency_name(currency: str) -> str:
    """Название валюты по-русски ('Китайский юань') или пустая строка."""
    return current_api.SUPPORTED_CURRENCIES.get(currency.upper(), "")


def currency_label(currency: str) -> str:
    """``CNY — Китайский юань``."""
    name = currency_name(currency)
    return f"{currency.upper()} — {name}" if name else currency.upper()


def default_account_name(account_type: str, currency: str) -> str:
    """Стандартное название нового счёта: «Наличные CNY», «Карта CNY»."""
    if account_type == "cash":
        return f"Наличные {currency}"
    if account_type == "card":
        return f"Карта {currency}"
    return f"Счёт {currency}"
