"""Inline-клавиатуры: главное меню и общие кнопки навигации."""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from telebot import types

Button = tuple[str, str]


def _is_button(item: object) -> bool:
    """Одиночная кнопка — кортеж из двух строк; строка кнопок — последовательность таких кортежей."""
    return isinstance(item, tuple) and len(item) == 2 and all(isinstance(part, str) for part in item)


def markup(*rows: Sequence[Button] | Button | None) -> types.InlineKeyboardMarkup:
    """Собирает клавиатуру из аргументов.

    Аргумент — либо одиночная кнопка ``(текст, данные)`` (получает свою строку),
    либо последовательность кнопок (одна строка), либо ``None`` (пропускается).
    """
    keyboard = types.InlineKeyboardMarkup()
    for row in rows:
        if not row:
            continue
        buttons = [row] if _is_button(row) else list(row)
        keyboard.row(*[types.InlineKeyboardButton(text=text, callback_data=data) for text, data in buttons])
    return keyboard


def grid(buttons: Iterable[Button], per_row: int = 2) -> list[list[Button]]:
    """Раскладывает кнопки в строки по ``per_row`` штук."""
    items = list(buttons)
    return [items[index:index + per_row] for index in range(0, len(items), per_row)]


def single(text: str, data: str) -> list[Button]:
    return [(text, data)]


BACK = ("◀️ В меню", "menu")

MAIN_MENU_WITH_TRIP: tuple[tuple[Button, ...], ...] = (
    (("💳 Мой кошелёк", "menu:wallet"), ("📊 Баланс", "menu:balance")),
    (("✍️ Расходы", "menu:expenses"), ("🔁 Обмен валюты", "menu:exchange")),
    (("➕ Пополнить счёт", "menu:topup"), ("↔️ Перевод между счетами", "menu:transfer")),
    (("📈 Изменить курс", "menu:rate"), ("🧳 Мои путешествия", "menu:trips")),
    (("➕ Создать путешествие", "menu:newtrip"), ("⚙️ Настройки", "menu:settings")),
)

MAIN_MENU_NO_TRIP: tuple[tuple[Button, ...], ...] = (
    (("➕ Создать путешествие", "menu:newtrip"), ("🧳 Мои путешествия", "menu:trips")),
    single("⚙️ Настройки", "menu:settings"),
)


def main_menu(*, has_trip: bool) -> types.InlineKeyboardMarkup:
    """Главное меню; без текущего путешествия остаются путешествия и настройки."""
    return markup(*list(MAIN_MENU_WITH_TRIP if has_trip else MAIN_MENU_NO_TRIP))


def start_menu(*, has_trips: bool) -> types.InlineKeyboardMarkup:
    rows = [single("➕ Создать путешествие", "menu:newtrip")]
    if has_trips:
        rows.append(single("🧳 Мои путешествия", "menu:trips"))
    rows.append(single("⚙️ Настройки", "menu:settings"))
    return markup(*rows)


def menu_only() -> types.InlineKeyboardMarkup:
    return markup(BACK)

