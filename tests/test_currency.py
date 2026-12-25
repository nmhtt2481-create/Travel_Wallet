"""Тесты денежных вычислений: минорные единицы, округление, разбор и форматирование.

Проверяется точность без ``float``: ``0,1 + 0,2``-подобные эффекты исключены,
округление только конечных сумм Half-Up, число знаков зависит от валюты.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

import currency_service as money

import current_api


# --- Число знаков и минорные единицы ---------------------------------------- #
@pytest.mark.parametrize(
    ("currency", "expected"),
    [("RUB", 2), ("USD", 2), ("CNY", 2), ("EUR", 2), ("JPY", 0), ("KRW", 0), ("VND", 0),
     ("KWD", 3), ("BHD", 3), ("jpy", 0), (" rub ", 2)],
)
def test_exponent_follows_currency(currency, expected):
    assert money.exponent(currency) == expected


def test_every_supported_currency_has_an_exponent():
    for code in current_api.get_supported_currencies():
        assert money.exponent(code) in (0, 2, 3), code


@pytest.mark.parametrize(
    ("amount", "currency", "minor"),
    [
        (Decimal("100"), "CNY", 10000),
        (Decimal("12.50"), "RUB", 1250),
        (Decimal("0.01"), "USD", 1),
        (Decimal("1000"), "JPY", 1000),
        (Decimal("1.234"), "KWD", 1234),
        (Decimal("1280.00"), "RUB", 128000),
        (Decimal("3906.25"), "CNY", 390625),
    ],
)
def test_to_minor(amount, currency, minor):
    assert money.to_minor(amount, currency) == minor


@pytest.mark.parametrize(
    ("amount", "currency", "minor"),
    [(Decimal("12.345"), "RUB", 1235), (Decimal("12.344"), "RUB", 1234), (Decimal("1.005"), "RUB", 101),
     (Decimal("2.5"), "JPY", 3), (Decimal("1.2345"), "KWD", 1235)],
)
def test_to_minor_rounds_half_up(amount, currency, minor):
    assert money.to_minor(amount, currency) == minor


def test_from_minor_roundtrip():
    assert money.from_minor(128050, "RUB") == Decimal("1280.50")
    assert money.from_minor(1000, "JPY") == Decimal(1000)
    assert money.from_minor(1234, "KWD") == Decimal("1.234")


def test_fits_precision():
    assert money.fits_precision(Decimal("12.50"), "RUB")
    assert not money.fits_precision(Decimal("12.505"), "RUB")
    assert money.fits_precision(Decimal("100"), "JPY")
    assert not money.fits_precision(Decimal("100.5"), "JPY")
    assert money.fits_precision(Decimal("1.234"), "KWD")
    assert not money.fits_precision(Decimal("1.2345"), "KWD")


# --- Конвертация ------------------------------------------------------------ #
@pytest.mark.parametrize(
    ("minor", "src", "dst", "rate", "expected"),
    [
        # 10 000 RUB × 0,078125 CNY = 781,25 CNY
        (1000000, "RUB", "CNY", Decimal("0.078125"), 78125),
        # 100 CNY × 12,8 RUB = 1 280 RUB
        (10000, "CNY", "RUB", Decimal("12.8"), 128000),
        # 100 CNY × 12,82345 = 1 282,345 → 1 282,35 RUB (Half-Up)
        (10000, "CNY", "RUB", Decimal("12.82345"), 128235),
        # 100 CNY × 12,82344 = 1 282,344 → 1 282,34 RUB
        (10000, "CNY", "RUB", Decimal("12.82344"), 128234),
        # 1 000 JPY × 0,0067 USD = 6,70 USD (разные числа знаков)
        (1000, "JPY", "USD", Decimal("0.0067"), 670),
        # 6,70 USD → JPY: 6,70 × 149,25 = 999,975 → 1 000 JPY
        (670, "USD", "JPY", Decimal("149.25"), 1000),
        # 1 000 RUB × 0,0115 KWD = 11,5 KWD → 11 500 минорных единиц
        (100000, "RUB", "KWD", Decimal("0.0115"), 11500),
        (0, "RUB", "CNY", Decimal("0.078125"), 0),
    ],
)
def test_convert_minor(minor, src, dst, rate, expected):
    assert money.convert_minor(minor, src, dst, rate) == expected


def test_convert_minor_rejects_bad_rate():
    with pytest.raises(ValueError):
        money.convert_minor(100, "RUB", "CNY", Decimal(0))
    with pytest.raises(ValueError):
        money.convert_minor(100, "RUB", "CNY", Decimal("-1"))


def test_no_float_in_money_math():
    """Типичный пример ошибки float: 0,1 + 0,2 != 0,3 — на Decimal его нет."""
    assert Decimal("0.1") + Decimal("0.2") == Decimal("0.3")
    assert money.to_minor(Decimal("0.1") + Decimal("0.2"), "EUR") == 30


# --- Форматирование --------------------------------------------------------- #
NBSP = "\u00a0"


@pytest.mark.parametrize(
    ("minor", "currency", "text"),
    [
        (128050, "RUB", f"1{NBSP}280,5 RUB"),
        (128000, "RUB", f"1{NBSP}280 RUB"),
        (100000000, "RUB", f"1{NBSP}000{NBSP}000 RUB"),
        (1000, "JPY", f"1{NBSP}000 JPY"),
        (1005, "JPY", f"1{NBSP}005 JPY"),
        (1234, "KWD", "1,234 KWD"),
        (1200, "KWD", "1,2 KWD"),
        (0, "USD", "0 USD"),
        (5, "USD", "0,05 USD"),
        (-128050, "RUB", f"\u22121{NBSP}280,5 RUB"),
    ],
)
def test_format_money(minor, currency, text):
    assert money.format_money(minor, currency) == text


def test_format_money_without_code():
    assert money.format_money(128050, "RUB", code=False) == f"1{NBSP}280,5"


@pytest.mark.parametrize(
    ("rate", "text"),
    [
        (Decimal("12.8"), "12,8"),
        (Decimal("12.80"), "12,8"),
        (Decimal("0.078125"), "0,078125"),
        (Decimal("12.80176670415669686720831421"), "12,8017667"),
        (Decimal("15230.5"), f"15{NBSP}230,5"),
        (Decimal(1), "1"),
    ],
)
def test_format_rate(rate, text):
    assert money.format_rate(rate) == text


def test_format_decimal():
    assert money.format_decimal(Decimal("1000.50")) == f"1{NBSP}000,5"
    assert money.format_decimal(Decimal("-2.35")) == "\u22122,35"


# --- Разбор ввода ----------------------------------------------------------- #
@pytest.mark.parametrize(
    ("text", "value"),
    [
        ("100", Decimal(100)),
        ("12.50", Decimal("12.50")),
        ("12,50", Decimal("12.50")),
        ("100 000,50", Decimal("100000.50")),
        ("100\u00a0000,50", Decimal("100000.50")),
        ("1 000 000.5", Decimal("1000000.5")),
        ("1,234.567", Decimal("1234.567")),
        ("1.234,567", Decimal("1234.567")),
        ("  42  ", Decimal(42)),
        ("0", Decimal(0)),
        ("100.500", Decimal("100.500")),
    ],
)
def test_parse_number_valid(text, value):
    assert money.parse_number(text) == value


@pytest.mark.parametrize(
    "text",
    ["", "-5", "−5", "+5", "abc", "1e5", "1.2.3", "12,5,0", "100.", ".5", "1 000 000 000 000 000 000",
     "NaN", "Infinity", "1,234,567", "сто", "100 рублей"],
)
def test_parse_number_invalid(text):
    assert money.parse_number(text) is None


def test_parse_amount():
    assert money.parse_amount("100", "CNY") == 10000
    assert money.parse_amount("12,50", "RUB") == 1250
    assert money.parse_amount("100", "JPY") == 100


@pytest.mark.parametrize("text", ["0", "0,00", "-100", "abc", ""])
def test_parse_amount_rejects_non_positive_or_garbage(text):
    with pytest.raises(money.MoneyInputError):
        money.parse_amount(text, "RUB")


def test_parse_amount_rejects_excess_decimals():
    with pytest.raises(money.MoneyInputError):
        money.parse_amount("12.505", "RUB")
    with pytest.raises(money.MoneyInputError):
        money.parse_amount("100.5", "JPY")
    with pytest.raises(money.MoneyInputError):
        money.parse_amount("1.2345", "KWD")
    assert money.parse_amount("1.234", "KWD") == 1234


def test_parse_rate():
    assert money.parse_rate("12,8") == Decimal("12.8")
    assert money.parse_rate("0.078125") == Decimal("0.078125")
    for bad in ("0", "-1", "abc", ""):
        with pytest.raises(money.MoneyInputError):
            money.parse_rate(bad)


def test_parse_rate_rejects_unrealistic_values():
    """Дефект независимой проверки: огромный курс выводил вычисления за пределы точности Decimal."""
    assert money.parse_rate("1000000000") == money.MAX_RATE
    for bad in ("1000000001", "999999999999999"):
        with pytest.raises(money.MoneyInputError, match="слишком велик"):
            money.parse_rate(bad)


def test_format_rate_keeps_significant_digits_of_small_rate():
    assert money.format_rate(Decimal("0.0000000001")) == "0,0000000001"
    assert money.format_rate(Decimal("0.000047")) == "0,000047"


def test_convert_minor_reports_overflow_as_input_error():
    with pytest.raises(money.MoneyInputError, match="Слишком большая"):
        money.convert_minor(10 ** 20, "RUB", "CNY", Decimal("1e9"))


# --- Разбор сообщения о расходе --------------------------------------------- #
def test_parse_expense_plain_amount():
    parsed = money.parse_expense_input("100")
    assert parsed is not None
    assert (parsed.amount, parsed.currency, parsed.comment) == (Decimal(100), None, None)


def test_parse_expense_with_comment():
    parsed = money.parse_expense_input("100 Обед")
    assert parsed is not None
    assert parsed.amount == Decimal(100)
    assert parsed.comment == "Обед"
    assert parsed.currency is None


def test_parse_expense_with_currency_and_comment():
    parsed = money.parse_expense_input("100 usd Обед в кафе")
    assert parsed is not None
    assert parsed.currency == "USD"
    assert parsed.comment == "Обед в кафе"


def test_parse_expense_fractional_and_decimal_variants():
    for text in ("12.50", "12,50"):
        parsed = money.parse_expense_input(f"{text} Такси")
        assert parsed is not None and parsed.amount == Decimal("12.50") and parsed.comment == "Такси"


def test_parse_expense_grouped_number():
    parsed = money.parse_expense_input("1 500 Отель")
    assert parsed is not None and parsed.amount == Decimal(1500)


@pytest.mark.parametrize("text", ["Обед", "-100", "−100", "привет", "", "1.2.3 обед"])
def test_parse_expense_rejects_garbage(text):
    assert money.parse_expense_input(text) is None


@pytest.mark.parametrize("text", ["0", "0,00", "0.00 Обед"])
def test_parse_expense_zero_is_recognized_but_not_positive(text):
    parsed = money.parse_expense_input(text)
    assert parsed is not None and parsed.amount == 0


def test_parse_expense_unknown_three_letter_word_is_comment():
    parsed = money.parse_expense_input("100 abc")
    assert parsed is not None and parsed.currency is None and parsed.comment == "abc"


def test_parse_expense_lowercase_currency_only_for_common_ones():
    """Замечание независимой проверки: «3 cup of coffee» превращалось в расход в кубинских песо."""
    for text in ("3 cup of coffee", "5 all inclusive", "20 top up", "100 try it"):
        parsed = money.parse_expense_input(text)
        assert parsed is not None and parsed.currency is None, text
    assert money.parse_expense_input("3 cup of coffee").comment == "cup of coffee"
    assert money.parse_expense_input("100 usd Обед").currency == "USD"
    assert money.parse_expense_input("100 USD Обед").currency == "USD"
    assert money.parse_expense_input("100 TOP").currency == "TOP"            # заглавными — любой код
    assert money.parse_expense_input("12.50USD Обед").currency == "USD"      # код слит с суммой


@pytest.mark.parametrize("text", ["1e5", "100abc", "100USDx", "12.50USDx"])
def test_parse_expense_rejects_number_glued_to_a_word(text):
    """Замечание независимой проверки: «1e5» превращалось в расход «1» с комментарием «e5»."""
    assert money.parse_expense_input(text) is None


def test_parse_expense_ignores_invisible_characters():
    parsed = money.parse_expense_input("100\u200b")
    assert parsed is not None and parsed.comment is None


def test_parse_expense_comment_is_trimmed_and_cut():
    parsed = money.parse_expense_input("100   Обед   в   кафе  ")
    assert parsed is not None and parsed.comment == "Обед в кафе"
    long = money.parse_expense_input("100 " + "а" * 300)
    assert long is not None and len(long.comment) == money.MAX_COMMENT_LENGTH


# --- Справочные названия ---------------------------------------------------- #
def test_currency_labels():
    assert money.currency_name("CNY") == "Китайский юань"
    assert money.currency_name("XXX") == ""
    assert money.currency_label("cny") == "CNY — Китайский юань"
    assert money.currency_label("XXX") == "XXX"


def test_default_account_names():
    assert money.default_account_name("cash", "CNY") == "Наличные CNY"
    assert money.default_account_name("card", "RUB") == "Карта RUB"
    assert money.default_account_name("other", "USD") == "Счёт USD"


def test_clean_text():
    assert money.clean_text("  Обед\n\n в   кафе ", 50) == "Обед в кафе"
    assert money.clean_text("   ", 50) is None
    assert money.clean_text(None, 50) is None
    assert money.clean_text("abcdef", 3) == "abc"
