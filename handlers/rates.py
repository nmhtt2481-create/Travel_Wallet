"""Изменение учётного курса путешествия: вручную или актуальный из сервиса курсов.

Новый курс меняет только эквивалент оставшихся средств в домашней валюте:
остатки счетов, суммы прошлых расходов и курсы уже проведённых обменов
не пересчитываются. История курсов сохраняется.
"""

from __future__ import annotations

from decimal import Decimal

import currency_service as money
import current_api
import runtime
import transaction_service as ts
import wallet_service as ws
from api_client import describe_api_error
from database import format_timestamp
from dialog import Context, Step, callback, cancel_button, cb, error_line, esc, show_step, step
from handlers import common
from keyboards import main_menu, markup, single


def start(ctx: Context) -> None:
    wallet = common.load_wallet(ctx)
    if wallet is None:
        common.no_trip_screen(ctx)
        return
    trip = wallet.trip
    if not trip.has_exchange:
        ctx.show(
            f"📈 В путешествии «{esc(trip.name)}» домашняя и местная валюты совпадают "
            f"({trip.home_currency}) — учётный курс всегда 1:1.",
            main_menu(has_trip=True),
        )
        return
    ctx.begin("rate:manual", trip_id=trip.id)
    show_step(ctx)


def _trip(ctx: Context, conn):
    return ws.require_trip(conn, ctx.user.id, ctx.data["trip_id"])


@step("rate:manual", "Изменение курса")
class RateManualStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            trip = _trip(ctx, conn)
            history = ws.accounting_rate_history(conn, trip, 2)
        destination, home = trip.destination_currency, trip.home_currency
        lines = [
            "📈 <b>Изменение учётного курса</b>",
            f"Текущий: 1 {destination} = {money.format_rate(trip.accounting_rate)} {home}",
        ]
        if len(history) > 1:
            when = format_timestamp(history[1][1], ctx.user.utc_offset_minutes)
            lines.append(f"Предыдущий: {money.format_rate(history[1][0])} {home} ({when})")
        lines += ["", f"Введите новый курс: 1 {destination} = ? {home}"]
        ctx.display(
            error_line(error) + "\n".join(lines),
            markup(single("🔁 Взять актуальный курс из сервиса", cb("rate:api", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        try:
            rate = money.parse_rate(text)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        ctx.go("rate:confirm", new_rate=ws.rate_text(rate), source="manual")
        show_step(ctx)


@step("rate:confirm", "Изменение курса: подтверждение")
class RateConfirmStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip = _trip(ctx, conn)
        destination, home = trip.destination_currency, trip.home_currency
        new_rate = Decimal(data["new_rate"])
        source_note = "актуальный курс из сервиса" if data.get("source") == "api" else "введённый вами курс"
        lines = [
            f"📈 <b>Установить {source_note}?</b>",
            f"1 {destination}: {money.format_rate(trip.accounting_rate)} → <b>{money.format_rate(new_rate)}</b> {home}",
            "",
            f"Остатки счетов и прошлые операции не изменятся — обновится только эквивалент в {home}.",
        ]
        ctx.display(
            error_line(error) + "\n".join(lines),
            markup(single("✅ Установить", cb("rate:ok", ctx)), single("❌ Отмена", cb("rate:cancel", ctx))),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Подтвердите изменение курса кнопкой под сообщением.")


def _in_flow(ctx: Context, nonce: str) -> bool:
    return ctx.state is not None and ctx.nonce == nonce and (ctx.step_name or "").startswith("rate:")


@callback("rate")
def on_rate_button(ctx: Context, args: list[str]) -> None:
    action, nonce = args[0], args[-1]
    if action == "api":
        if not ctx.matches("rate:manual", nonce):
            ctx.stale()
            return
        ctx.answer("Запрашиваю актуальный курс…")
        with runtime.get_db().read() as conn:
            trip = _trip(ctx, conn)
        try:
            rate = runtime.get_api().rate(trip.destination_currency, trip.home_currency)
        except current_api.APIError as exc:
            show_step(ctx, error=describe_api_error(exc))
            return
        ctx.go("rate:confirm", new_rate=ws.rate_text(rate), source="api")
        show_step(ctx)
    elif action == "ok":
        if not ctx.matches("rate:confirm", nonce):
            ctx.stale()
            return
        _apply(ctx)
    elif action == "cancel":
        if not _in_flow(ctx, nonce):
            ctx.stale()
            return
        ctx.clear()
        ctx.show("Курс не изменён.", main_menu(has_trip=True))
    else:
        ctx.answer()


def _apply(ctx: Context) -> None:
    data = ctx.data
    try:
        with runtime.get_db().transaction() as conn:
            trip = _trip(ctx, conn)
            previous = trip.accounting_rate
            source = ws.RATE_API if data.get("source") == "api" else ws.RATE_MANUAL
            tx = ts.change_rate(conn, trip, Decimal(data["new_rate"]), source=source)
            summary = ws.summarize(conn, ws.require_trip(conn, ctx.user.id, trip.id))
            ctx.clear(conn)
    except (ts.TransactionError, ws.WalletError) as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    destination, home = trip.destination_currency, trip.home_currency
    total = money.format_money(summary.home_total, home)
    if summary.unvalued:
        total += " (без учёта валют без курса)"
    ctx.show(
        f"✅ <b>Курс изменён</b>\n"
        f"1 {destination}: {money.format_rate(previous)} → <b>{money.format_rate(tx.exchange_rate or 0)}</b> {home}\n"
        f"Остатки счетов не изменились. Эквивалент в {home}: {total}",
        main_menu(has_trip=True),
    )
