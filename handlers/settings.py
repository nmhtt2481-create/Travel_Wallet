"""Настройки пользователя: часовой пояс, по которому показывается время операций."""

from __future__ import annotations

import runtime
import wallet_service as ws
from dialog import Context, callback, esc
from keyboards import grid, markup

#: Смещения от UTC в минутах: целые часы от −12 до +14 и зоны с получасом.
UTC_OFFSETS = sorted(set(range(-12 * 60, 14 * 60 + 60, 60)) | {210, 270, 330, 345, 390})


def offset_label(minutes: int) -> str:
    """``UTC+3``, ``UTC+5:30``, ``UTC−5``, ``UTC``."""
    if minutes == 0:
        return "UTC"
    hours, part = divmod(abs(minutes), 60)
    sign = "+" if minutes > 0 else "\u2212"
    return f"UTC{sign}{hours}" + (f":{part:02d}" if part else "")


def show_settings(ctx: Context) -> None:
    label = offset_label(ctx.user.utc_offset_minutes)
    ctx.show(
        f"⚙️ <b>Настройки</b>\n\n🕐 Часовой пояс: <b>{label}</b>\n"
        "По нему показывается дата и время операций в истории и расходах за сегодня.",
        markup(
            ("🕐 Изменить часовой пояс", "set:tz"),
            ("❓ Справка", "menu:help"),
            ("◀️ В меню", "menu"),
        ),
    )


def show_timezones(ctx: Context) -> None:
    current = ctx.user.utc_offset_minutes
    buttons = [
        (f"● {offset_label(minutes)}" if minutes == current else offset_label(minutes), f"set:tzz:{minutes}")
        for minutes in UTC_OFFSETS
    ]
    rows = grid(buttons, per_row=4)
    rows.append([("◀️ Назад", "menu:settings")])
    ctx.show("🕐 <b>Часовой пояс</b>\nВыберите пояс места, где вы находитесь.", markup(*rows))


@callback("set")
def on_settings_button(ctx: Context, args: list[str]) -> None:
    action = args[0]
    if action == "tz":
        show_timezones(ctx)
        return
    if action != "tzz":
        ctx.answer()
        return
    try:
        minutes = int(args[1])
        with runtime.get_db().transaction() as conn:
            ctx.user = ws.set_utc_offset(conn, ctx.user, minutes)
    except (ValueError, ws.WalletError) as exc:
        ctx.answer(f"Не удалось сохранить часовой пояс: {esc(exc)}", alert=True)
    show_settings(ctx)
