"""Команды /start и /help, стартовый экран и главный экран «Мой кошелёк» с меню."""

from __future__ import annotations

import runtime
import transaction_service as ts
import wallet_service as ws
from dialog import STEPS, Context, cb, esc
from handlers import common, ops_text
from keyboards import BACK, main_menu, markup, single, start_menu
from models import ACCOUNT_TYPES, ACCOUNT_TYPE_ICONS, ACCOUNT_TYPE_LABELS, REVERSAL
import currency_service as money

START_TEXT = (
    "👋 Привет! Я <b>Travel Wallet</b> — мультивалютный кошелёк путешественника.\n\n"
    "Веду наличные и карты в разных валютах, записываю расходы, обмен и пополнения, "
    "показываю, сколько всего денег и сколько потрачено.\n\n"
    "Начните с создания путешествия."
)

HELP_TEXT = (
    "❓ <b>Справка</b>\n\n"
    "<b>Расход</b> — просто отправьте сумму: <code>100</code> или <code>100 Обед</code>. "
    "По умолчанию сумма считается в валюте страны назначения.\n"
    "• <code>100 usd Обед</code> — расход в другой валюте.\n"
    "• Запятая или точка в дробях одинаково подходят: <code>12,50</code>.\n\n"
    "<b>Кнопки меню</b>\n"
    "• 💳 Мой кошелёк — счета, остатки и последние операции.\n"
    "• 📊 Баланс — общая сумма в валюте назначения и в домашней валюте.\n"
    "• 🔁 Обмен валюты, ↔️ Перевод между счетами, ➕ Пополнить счёт.\n"
    "• 📈 Изменить курс — вручную или актуальный из сервиса курсов.\n"
    "• 🧳 Мои путешествия — переключение, завершение, удаление.\n\n"
    "<b>Команды</b>\n"
    "/start — главное меню\n/newtrip — создать путешествие\n/switch — выбрать путешествие\n"
    "/balance — баланс\n/wallet — счета и остатки\n/history — история операций\n"
    "/setrate — изменить учётный курс\n/exchange — обмен валюты\n/transfer — перевод между счетами\n"
    "/topup — пополнить счёт\n/cancel — отменить начатое действие"
)


def register(bot, run_command) -> None:
    bot.register_message_handler(lambda m: run_command(m, cmd_start), commands=["start"], chat_types=["private"])
    bot.register_message_handler(lambda m: run_command(m, cmd_help), commands=["help"], chat_types=["private"])


def cmd_start(ctx: Context) -> None:
    if ctx.state is not None:
        step_obj = STEPS.get(ctx.step_name or "")
        title = step_obj.title if step_obj else "действие"
        ctx.show(
            f"У вас есть незавершённое действие: «{esc(title)}».\nПродолжить его или отменить?",
            markup(
                single("▶️ Продолжить", cb("dlg:resume", ctx)),
                single("❌ Отменить и открыть меню", cb("dlg:cancel", ctx)),
            ),
        )
        return
    show_home(ctx)


def cmd_help(ctx: Context) -> None:
    ctx.show(HELP_TEXT, markup(BACK))


def show_home(ctx: Context) -> None:
    """Главный экран: кошелёк текущего путешествия или приглашение создать его."""
    with runtime.get_db().read() as conn:
        trip = ws.active_trip(conn, ctx.user)
    if trip is None:
        ctx.show(START_TEXT, start_menu(has_trips=common.has_trips(ctx)))
        return
    show_wallet(ctx, trip.id)


def show_wallet(ctx: Context, trip_id: int | None = None) -> None:
    """Экран «Мой кошелёк» с полным меню."""
    with runtime.get_db().read() as conn:
        trip = ws.require_trip(conn, ctx.user.id, trip_id) if trip_id else ws.active_trip(conn, ctx.user)
        if trip is None:
            ctx.show(START_TEXT, start_menu(has_trips=common.has_trips(ctx)))
            return
        summary = ws.summarize(conn, trip)
        recent = ts.recent_transactions(conn, trip, 3)
        names = ws.account_names(conn, trip.id)
        entries = {tx.id: ts.ledger_entries(conn, tx.id) for tx in recent if tx.transaction_type == REVERSAL}
    ctx.show(wallet_text(trip, summary, recent, names, entries), main_menu(has_trip=True))


def wallet_text(trip, summary, recent, names, entries) -> str:
    home, destination = trip.home_currency, trip.destination_currency
    lines = [f"💳 <b>Мой кошелёк — {esc(trip.name)}</b>"]
    if trip.has_exchange:
        lines.append(f"{home} → {destination} · 1 {destination} = {money.format_rate(trip.accounting_rate)} {home}")
    lines.append("")
    by_type: dict[str, list] = {}
    for view in summary.accounts:
        by_type.setdefault(view.account.account_type, []).append(view)
    for account_type in ACCOUNT_TYPES:
        views = by_type.get(account_type)
        if not views:
            continue
        lines.append(f"{ACCOUNT_TYPE_ICONS[account_type]} <b>{ACCOUNT_TYPE_LABELS[account_type]}</b>")
        for view in views:
            account = view.account
            text = f"• {esc(account.name)}: <b>{money.format_money(view.balance, account.currency)}</b>"
            if account.currency != home and view.balance:
                if view.home_value is not None:
                    text += f" ≈ {money.format_money(view.home_value, home)}"
                else:
                    text += " — нет курса"
            lines.append(text)
    lines.append("")
    if trip.has_exchange:
        total = f"Всего в {home}: <b>{money.format_money(summary.home_total, home)}</b>"
        if summary.unvalued:
            total += " без учёта: " + ", ".join(summary.unvalued)
        lines.append(total)
        lines.append(f"В валюте назначения: {money.format_money(summary.destination_total, destination)}")
    if summary.unvalued:
        lines.append("⚠️ Чтобы оценить эти валюты, запросите курс в разделе «Баланс».")
    if recent:
        lines.append("")
        lines.append("Последние операции:")
        for tx in recent:
            lines.append("• " + ops_text.short_line(tx, trip, names, entries.get(tx.id)))
    return "\n".join(lines)
