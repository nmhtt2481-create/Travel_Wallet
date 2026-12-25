"""Обмен валюты между счетами и переводы в одной валюте.

Обмен: счёт списания → счёт зачисления → сумма → курс (из сервиса, вручную
или по сумме выдачи) → подтверждение. Если валюты счетов совпадают, операция
проводится как перевод без конвертации.
"""

from __future__ import annotations

from decimal import Decimal

import currency_service as money
import current_api
import runtime
import transaction_service as ts
import wallet_service as ws
from api_client import RateApi, describe_api_error, retry_allowed
from dialog import (
    Context,
    Step,
    callback,
    cancel_button,
    cb,
    error_line,
    esc,
    interrupted_loading,
    is_loading,
    show_step,
    start_loading,
    step,
)
from handlers import accounts, common
from keyboards import main_menu, markup, single
from models import Account, Trip

KIND_EXCHANGE = "exchange"
KIND_TRANSFER = "transfer"
TITLES = {KIND_EXCHANGE: "🔁 <b>Обмен валюты</b>", KIND_TRANSFER: "↔️ <b>Перевод между счетами</b>"}
RATE_SOURCE_LABELS = {"api": "из сервиса курсов", "manual": "введён вручную", "sum": "по сумме выдачи"}


def start_flow(ctx: Context, kind: str) -> None:
    wallet = common.load_wallet(ctx)
    if wallet is None:
        common.no_trip_screen(ctx)
        return
    if not any(wallet.balance(account) > 0 for account in wallet.accounts):
        ctx.show(
            "На счетах пока нет средств — сначала пополните счёт.",
            markup(single("➕ Пополнить счёт", "menu:topup"), ("◀️ В меню", "menu")),
        )
        return
    ctx.begin("x:source", kind=kind, trip_id=wallet.trip.id)
    show_step(ctx)


def _accounts(ctx: Context, conn) -> tuple[Trip, Account | None, Account | None]:
    data = ctx.data
    trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
    source = ws.get_account(conn, ctx.user.id, data.get("src_id"))
    destination = ws.get_account(conn, ctx.user.id, data.get("dest_id"))
    return trip, source, destination


# --- Шаги -------------------------------------------------------------------- #
@step("x:source", "Обмен: счёт списания")
class SourceStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            balances = ws.trip_balances(conn, trip.id)
            funded = [a for a in ws.list_accounts(conn, trip.id) if balances.get(a.id, 0) > 0]
        rows = [(common.account_label(a, balances.get(a.id)), cb(f"x:src:{a.id}", ctx)) for a in funded]
        rows.append(cancel_button(ctx))
        ctx.display(error_line(error) + f"{TITLES[data['kind']]}\n\nС какого счёта списать?", markup(*rows))

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Выберите счёт кнопкой под сообщением.")


@step("x:dest", "Обмен: счёт зачисления")
class DestinationStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip, source, _ = _accounts(ctx, conn)
            if source is None:
                ctx.go("x:source")
                show_step(ctx)
                return
            candidates = [
                a
                for a in ws.list_accounts(conn, trip.id)
                if a.id != source.id and (data["kind"] == KIND_EXCHANGE or a.currency == source.currency)
            ]
            balances = ws.trip_balances(conn, trip.id)
        rows = [(common.account_label(a, balances.get(a.id)), cb(f"x:dst:{a.id}", ctx)) for a in candidates]
        rows.append(("➕ Новый счёт", cb("x:new", ctx)))
        rows.append(cancel_button(ctx))
        if candidates:
            note = ""
        elif data["kind"] == KIND_TRANSFER:
            note = (
                "\nСчёта в той же валюте пока нет — создайте новый. Счёт в другой валюте не подойдёт: "
                "для этого нужен «Обмен валюты»."
            )
        else:
            note = "\nПодходящего счёта пока нет — создайте новый."
        ctx.display(
            error_line(error)
            + f"{TITLES[data['kind']]}\n\nСписание с «{esc(source.name)}».\nНа какой счёт зачислить?{note}",
            markup(*rows),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Выберите счёт кнопкой под сообщением.")


@step("x:amount", "Обмен: сумма")
class AmountStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            _, source, destination = _accounts(ctx, conn)
            if source is None:
                ctx.go("x:source")
                show_step(ctx)
                return
            if destination is None:
                ctx.go("x:dest")
                show_step(ctx)
                return
            balance = ws.account_balance(conn, source.id)
        verb = "перевести" if source.currency == destination.currency else "обменять"
        ctx.display(
            error_line(error)
            + f"{TITLES[ctx.data['kind']]}\n\nСколько {source.currency} {verb} с «{esc(source.name)}» "
            f"на «{esc(destination.name)}»?\nДоступно: {money.format_money(balance, source.currency)}",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        with runtime.get_db().read() as conn:
            _, source, destination = _accounts(ctx, conn)
            balance = ws.account_balance(conn, source.id) if source else 0
        if source is None or destination is None:
            ctx.go("x:source")
            show_step(ctx)
            return
        try:
            amount = money.parse_amount(text, source.currency)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        if amount > balance:
            show_step(
                ctx,
                error=f"На счёте «{source.name}» только {money.format_money(balance, source.currency)}.",
            )
            return
        if source.currency == destination.currency:
            ctx.go("x:rate", amount=amount, credit=amount, rate=None, rate_source="same", commission=0,
                   error=None, loading=False)
            show_step(ctx)
            return
        ctx.go("x:rate", amount=amount, commission=0)
        start_loading(ctx)
        show_step(ctx)
        _fetch_rate(ctx)


@step("x:manual_rate", "Обмен: свой курс")
class ManualRateStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            _, source, destination = _accounts(ctx, conn)
        ctx.display(
            error_line(error)
            + f"✏️ Введите курс: 1 {source.currency} = ? {destination.currency}.\n"
            f"Например: 0,078125 — если за 1 {source.currency} дают 0,078125 {destination.currency}.",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        with runtime.get_db().read() as conn:
            _, source, destination = _accounts(ctx, conn)
        try:
            rate = money.parse_rate(text)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        credit = money.convert_minor(ctx.data["amount"], source.currency, destination.currency, rate)
        if credit <= 0:
            show_step(ctx, error="Сумма зачисления получается меньше минимальной — проверьте курс.")
            return
        ctx.go("x:rate", rate=ws.rate_text(rate), credit=credit, rate_source="manual", error=None)
        show_step(ctx)


@step("x:manual_sum", "Обмен: сумма выдачи")
class ManualSumStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            _, source, destination = _accounts(ctx, conn)
        given = money.format_money(ctx.data["amount"], source.currency)
        ctx.display(
            error_line(error)
            + f"💰 Сколько {destination.currency} вам выдали за {given}?",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        with runtime.get_db().read() as conn:
            _, source, destination = _accounts(ctx, conn)
        try:
            received = money.parse_amount(text, destination.currency)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        rate = money.from_minor(received, destination.currency) / money.from_minor(ctx.data["amount"], source.currency)
        ctx.go("x:rate", rate=ws.rate_text(rate), credit=received, rate_source="sum", error=None)
        show_step(ctx)


@step("x:commission", "Обмен: комиссия")
class CommissionStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            _, source, _ = _accounts(ctx, conn)
        ctx.display(
            error_line(error)
            + f"💸 Комиссия обменника в {source.currency}. Она добавляется к сумме списания.\n"
            "Отправьте сумму или 0, если комиссии нет.",
            markup(single("0 — без комиссии", cb("x:fee_zero", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        with runtime.get_db().read() as conn:
            _, source, _ = _accounts(ctx, conn)
        value = money.parse_number(text)
        if value is None or value < 0 or not money.fits_precision(value, source.currency):
            show_step(ctx, error=f"Не понял комиссию. Укажите сумму в {source.currency} или 0.")
            return
        ctx.go("x:rate", commission=money.to_minor(value, source.currency))
        show_step(ctx)


@step("x:comment", "Обмен: комментарий")
class CommentStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error) + "✏️ Введите комментарий к операции.",
            markup(single("⏭ Без комментария", cb("x:comment_skip", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        ctx.go("x:rate", comment=money.clean_text(text, money.MAX_COMMENT_LENGTH))
        show_step(ctx)


@step("x:rate", "Обмен: подтверждение")
class RateStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        interrupted_loading(ctx)
        data = ctx.data
        if is_loading(ctx):
            ctx.display("⏳ Запрашиваю курс у сервиса курсов…", markup(cancel_button(ctx)))
            return
        with runtime.get_db().read() as conn:
            trip, source, destination = _accounts(ctx, conn)
            if source is None or destination is None:
                ctx.go("x:source")
                show_step(ctx)
                return
            source_balance = ws.account_balance(conn, source.id)
        kind = data["kind"]
        debit = data["amount"] + data.get("commission", 0)
        buttons: list[tuple[str, str]] = []
        if source.currency == destination.currency:
            lines = [
                TITLES[kind],
                f"С «{esc(source.name)}»: −{money.format_money(debit, source.currency)}",
                f"На «{esc(destination.name)}»: +{money.format_money(data['credit'], destination.currency)}",
            ]
            if data.get("comment"):
                lines.append(f"Комментарий: {esc(data['comment'])}")
            buttons = [("✅ Да, перевести", cb("x:ok", ctx))]
        else:
            lines = [
                TITLES[kind],
                f"Списание: −{money.format_money(debit, source.currency)} с «{esc(source.name)}» "
                f"(на счёте {money.format_money(source_balance, source.currency)})",
            ]
            if data.get("error"):
                lines.append("Зачисление: курс пока не получен")
            else:
                lines.extend(
                    [
                        f"Зачисление: +{money.format_money(data['credit'], destination.currency)} "
                        f"на «{esc(destination.name)}»",
                        f"Курс: 1 {source.currency} = {money.format_rate(Decimal(data['rate']))} "
                        f"{destination.currency} ({RATE_SOURCE_LABELS.get(data.get('rate_source'), '')})",
                    ]
                )
            if data.get("commission"):
                lines.append(
                    f"Комиссия: {money.format_money(data['commission'], source.currency)} — добавляется к списанию"
                )
            if data.get("comment"):
                lines.append(f"Комментарий: {esc(data['comment'])}")
            if data.get("error"):
                error = error or str(data["error"])
                if data.get("retry", True):
                    buttons.append(("🔁 Повторить запрос", cb("x:retry", ctx)))
            else:
                buttons.append(("✅ Подтвердить", cb("x:ok", ctx)))
            buttons.extend(
                [
                    ("✏️ Свой курс", cb("x:manual", ctx)),
                    ("💰 Знаю сумму выдачи", cb("x:sum", ctx)),
                ]
            )
            if not data.get("error"):
                buttons.extend([("💸 Комиссия", cb("x:fee", ctx)), ("✏️ Комментарий", cb("x:comment", ctx))])
        buttons.append(("❌ Отмена", cb("x:cancel", ctx)))
        ctx.display(error_line(error) + "\n".join(lines), markup(*[single(*button) for button in buttons]))


# --- Курс из сервиса --------------------------------------------------------- #
def _fetch_rate(ctx: Context) -> None:
    """Запрашивает конвертацию суммы у сервиса курсов и сохраняет курс операции."""
    data = ctx.data
    with runtime.get_db().read() as conn:
        _, source, destination = _accounts(ctx, conn)
    try:
        result = runtime.get_api().convert(
            money.from_minor(data["amount"], source.currency), source.currency, destination.currency
        )
        rate = RateApi.rate_from(result)
        credit = money.to_minor(result.converted_amount, destination.currency)
    except current_api.APIError as exc:
        ctx.patch(loading=False, error=describe_api_error(exc), retry=retry_allowed(exc))
        show_step(ctx)
        return
    if credit <= 0:
        ctx.patch(loading=False, error="Сумма зачисления получается меньше минимальной — увеличьте сумму.",
                  retry=False)
        show_step(ctx)
        return
    with runtime.get_db().transaction() as conn:
        trip, _, _ = _accounts(ctx, conn)
        ws.save_rate(conn, trip.id, source.currency, destination.currency, rate, ws.RATE_API)
    ctx.patch(loading=False, rate=ws.rate_text(rate), credit=credit, rate_source="api", error=None, retry=True)
    show_step(ctx)


# --- Кнопки ------------------------------------------------------------------ #
def _in_flow(ctx: Context, nonce: str) -> bool:
    return ctx.state is not None and ctx.nonce == nonce and (ctx.step_name or "").startswith("x:")


@callback("x")
def on_exchange_button(ctx: Context, args: list[str]) -> None:
    action, nonce = args[0], args[-1]
    if not _in_flow(ctx, nonce):
        ctx.stale()
        return
    if action == "src":
        ctx.go("x:dest", src_id=int(args[1]))
        show_step(ctx)
    elif action == "dst":
        with runtime.get_db().read() as conn:
            destination = ws.get_account(conn, ctx.user.id, int(args[1]))
        if destination is None or destination.id == ctx.data.get("src_id"):
            ctx.answer("Этот счёт нельзя использовать для зачисления.", alert=True)
            show_step(ctx)
            return
        ctx.go("x:amount", dest_id=destination.id)
        show_step(ctx)
    elif action == "new":
        with runtime.get_db().read() as conn:
            _, source, _ = _accounts(ctx, conn)
        same_only = ctx.data["kind"] == KIND_TRANSFER
        accounts.start_new_account(
            ctx, return_state="x:amount", id_key="dest_id", currency=source.currency if same_only else None
        )
    elif action == "ok":
        if not ctx.matches("x:rate", nonce):
            ctx.stale()
            return
        if is_loading(ctx):
            ctx.answer("Дождитесь ответа сервиса курсов.")
            return
        _post(ctx, nonce)
    elif action == "cancel":
        ctx.clear()
        ctx.show("Операция отменена.", main_menu(has_trip=True))
    elif action == "manual":
        ctx.go("x:manual_rate")
        show_step(ctx)
    elif action == "sum":
        ctx.go("x:manual_sum")
        show_step(ctx)
    elif action == "fee":
        ctx.go("x:commission")
        show_step(ctx)
    elif action == "fee_zero":
        ctx.go("x:rate", commission=0)
        show_step(ctx)
    elif action == "comment":
        ctx.go("x:comment")
        show_step(ctx)
    elif action == "comment_skip":
        ctx.go("x:rate", comment=None)
        show_step(ctx)
    elif action == "retry":
        start_loading(ctx)
        show_step(ctx)
        _fetch_rate(ctx)
    else:
        ctx.answer()


def _post(ctx: Context, nonce: str) -> None:
    data = ctx.data
    try:
        with runtime.get_db().transaction() as conn:
            trip, source, destination = _accounts(ctx, conn)
            if source is None or destination is None:
                raise ts.TransactionError("Счета не найдены. Начните операцию заново.")
            if source.currency == destination.currency:
                tx = ts.record_transfer(
                    conn, trip, source=source, destination=destination, amount_minor=data["amount"],
                    comment=data.get("comment"), idempotency_key=f"transfer:{nonce}",
                )
            else:
                tx = ts.record_exchange(
                    conn, trip, source=source, destination=destination, amount_minor=data["amount"],
                    rate=Decimal(data["rate"]), commission_minor=data.get("commission", 0),
                    comment=data.get("comment"), idempotency_key=f"exchange:{nonce}",
                )
            source_balance = ws.account_balance(conn, source.id)
            destination_balance = ws.account_balance(conn, destination.id)
            ctx.clear(conn)
    except (ts.TransactionError, ws.WalletError) as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    title = "Перевод выполнен" if tx.transaction_type == ts.TRANSFER else "Обмен выполнен"
    ctx.show(
        f"✅ <b>{title}</b>\n"
        f"−{money.format_money(tx.source_amount, source.currency)} «{esc(source.name)}» → "
        f"+{money.format_money(tx.destination_amount, destination.currency)} «{esc(destination.name)}»\n"
        f"Остатки: «{esc(source.name)}» {money.format_money(source_balance, source.currency)}; "
        f"«{esc(destination.name)}» {money.format_money(destination_balance, destination.currency)}",
        main_menu(has_trip=True),
    )
