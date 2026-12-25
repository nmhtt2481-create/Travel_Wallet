"""Расходы: запись суммы сообщением, выбор счёта, подтверждение и экран «Расходы».

Основной сценарий требует минимум действий: пользователь отправляет «100»,
выбирает, чем оплатил, и подтверждает. Число по умолчанию понимается как сумма
в валюте назначения; другую валюту можно указать в сообщении («100 usd»)
или кнопкой «Другая валюта».
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from api_client import describe_api_error

import currency_service as money
import current_api
import runtime
import transaction_service as ts
import wallet_service as ws
from dialog import Context, Step, callback, cancel_button, cb, error_line, esc, show_step, step
from handlers import common, ops_text
from keyboards import main_menu, markup, single
from models import EXPENSE, Account

HINT_TEXT = (
    "✍️ Отправьте сумму — например <code>100</code> или <code>100 Обед</code> — "
    "и я запишу расход."
)


@dataclass(frozen=True)
class PaymentOption:
    """Счёт, которым можно оплатить расход, и сумма списания с него."""

    account: Account
    debit: int
    balance: int
    rate: Decimal | None

    @property
    def sufficient(self) -> bool:
        return self.balance >= self.debit


def _debit(conn, trip, amount_minor: int, currency: str, account: Account) -> tuple[int, Decimal | None] | None:
    """Списание со счёта и курс, по которому оно посчитано; ``None``, если курс неизвестен."""
    if account.currency == currency:
        return amount_minor, None
    rate = ws.conversion_rate(conn, trip, currency, account.currency)
    if rate is None:
        return None
    return money.convert_minor(amount_minor, currency, account.currency, rate), rate


def payment_options(
    conn, trip, accounts: list[Account], balances: dict[int, int], amount_minor: int, currency: str
) -> list[PaymentOption]:
    """Счета, которыми можно оплатить: сначала в валюте расхода, затем остальные (эквивалент по курсу).

    Счёт, на котором эквивалент расхода округляется до нуля, оплатить нельзя и в список он не попадает.
    """
    same: list[PaymentOption] = []
    other: list[PaymentOption] = []
    for account in accounts:
        result = _debit(conn, trip, amount_minor, currency, account)
        if result is None:
            continue
        debit, rate = result
        if debit <= 0:
            continue
        option = PaymentOption(account, debit, balances.get(account.id, 0), rate)
        (same if rate is None else other).append(option)
    return same + other


def too_small_for_accounts(
    conn, trip, accounts: list[Account], amount_minor: int, currency: str
) -> bool:
    """``True``, если расход в валюте каждого счёта округляется до нуля.

    Счёт без известного курса под этот случай не подпадает: для него проблема не в сумме, а в курсе.
    """
    if not accounts:
        return False
    computable = False
    for account in accounts:
        result = _debit(conn, trip, amount_minor, currency, account)
        if result is None:
            continue
        computable = True
        if result[0] > 0:
            return False
    return computable


def _options(ctx: Context, conn) -> list[PaymentOption]:
    data = ctx.data
    trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
    balances = ws.trip_balances(conn, trip.id)
    return payment_options(
        conn, trip, ws.list_accounts(conn, trip.id), balances, data["amount"], data["currency"]
    )


def start_from_text(ctx: Context, text: str) -> None:
    """Сообщение без команды при активном путешествии — попытка записать расход."""
    with runtime.get_db().read() as conn:
        trip = ws.active_trip(conn, ctx.user)
    if trip is None:
        common.no_trip_screen(ctx)
        return
    parsed = money.parse_expense_input(text)
    if parsed is None or parsed.amount <= 0:
        if any(char.isdigit() for char in text):
            text_out = (
                "⚠️ Не понял сумму. Отправьте число больше нуля, например <code>100</code> "
                "или <code>12,50 Обед</code>."
            )
        else:
            text_out = HINT_TEXT
        ctx.show(text_out, main_menu(has_trip=True))
        return
    currency = parsed.currency or trip.destination_currency
    try:
        amount = money.parse_amount(money.format_decimal(parsed.amount), currency)
    except money.MoneyInputError as exc:
        ctx.show(f"⚠️ {esc(str(exc))}", main_menu(has_trip=True))
        return
    ctx.begin("expense:account", trip_id=trip.id, amount=amount, currency=currency, comment=parsed.comment)
    show_step(ctx)


def show_expenses(ctx: Context) -> None:
    """Экран «Расходы»: подсказка, суммы за сегодня и за поездку, последние расходы."""
    wallet = common.load_wallet(ctx)
    if wallet is None:
        common.no_trip_screen(ctx)
        return
    trip = wallet.trip
    with runtime.get_db().read() as conn:
        today = ts.expense_totals(conn, trip, since=ts.day_start_string(ctx.user.utc_offset_minutes))
        total = ts.expense_totals(conn, trip)
        recent = ts.list_transactions(conn, trip, tx_type=EXPENSE, limit=3)
        names = ws.account_names(conn, trip.id)
    lines = [f"✍️ <b>Расходы — {esc(trip.name)}</b>"]
    currency_note = f" — расход в {trip.destination_currency}" if trip.has_exchange else ""
    lines.append(f"Просто отправьте сумму, например <code>100 Обед</code>{currency_note}.")
    lines.append("")
    lines.append(f"Сегодня: {_totals_text(today, trip)}")
    lines.append(f"За поездку: {_totals_text(total, trip)} · {total.count} шт.")
    if recent:
        lines.append("")
        lines.append("Последние расходы:")
        for tx in recent:
            lines.append("• " + ops_text.short_line(tx, trip, names))
    rows = [single("📜 История расходов", f"hist:page:{trip.id}:1:e.0.0.---"), ("◀️ В меню", "menu")]
    ctx.show("\n".join(lines), markup(*rows))


def _totals_text(totals: ts.ExpenseTotals, trip) -> str:
    parts = [money.format_money(amount, currency) for currency, amount in sorted(totals.by_currency.items())]
    text = ", ".join(parts) if parts else "0"
    if trip.has_exchange and totals.total_home:
        text += f" = {money.format_money(totals.total_home, trip.home_currency)}"
    return text


# --- Шаг: выбор счёта -------------------------------------------------------- #
@step("expense:account", "Расход: выбор счёта")
class ExpenseAccountStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            options = _options(ctx, conn)
            accounts = ws.list_accounts(conn, trip.id) if not options else []
            home_rate = ws.conversion_rate(conn, trip, data["currency"], trip.home_currency)
        lines = ["✍️ <b>Расход</b>", f"Сумма: <b>{money.format_money(data['amount'], data['currency'])}</b>"]
        if home_rate is not None and data["currency"] != trip.home_currency:
            home = money.convert_minor(data["amount"], data["currency"], trip.home_currency, home_rate)
            lines[-1] += f" = {money.format_money(home, trip.home_currency)}"
        if data.get("comment"):
            lines.append(f"Комментарий: {esc(data['comment'])}")
        lines.append("")
        lines.append("Чем оплатили?")
        rows: list[tuple[str, str]] = []
        for option in options:
            if not option.sufficient:
                suffix = "⚠️ недостаточно средств"
            elif option.account.currency == data["currency"]:
                suffix = money.format_money(option.balance, option.account.currency)
            else:
                suffix = f"спишется {money.format_money(option.debit, option.account.currency)}"
            rows.append((common.account_label(option.account, None, suffix), cb(f"exp:acct:{option.account.id}", ctx)))
        if not options:
            if too_small_for_accounts(conn, trip, accounts, data["amount"], data["currency"]):
                lines.append("Сумма слишком мала: в валюте счетов она округляется до нуля.")
            else:
                lines.append("Нет счёта, которым можно оплатить этот расход.")
        if not options and data["currency"] != trip.home_currency and home_rate is None:
            # третьей валюте не хватает курса до счетов — его можно запросить одним обращением
            rows.append((f"🔁 Запросить курс {data['currency']} → {trip.home_currency}", cb("exp:rate", ctx)))
        rows.append(("💱 Другая валюта", cb("exp:currency", ctx)))
        rows.append(("✏️ Комментарий", cb("exp:comment", ctx)))
        rows.append(cancel_button(ctx))
        ctx.display(error_line(error) + "\n".join(lines), markup(*rows))

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Выберите счёт кнопкой под сообщением.")


# --- Шаг: подтверждение ------------------------------------------------------ #
@step("expense:confirm", "Расход: подтверждение")
class ExpenseConfirmStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            account = ws.get_account(conn, ctx.user.id, data.get("account_id"))
            if account is None:
                ctx.go("expense:account")
                show_step(ctx)
                return
            rate = ws.conversion_rate(conn, trip, data["currency"], account.currency)
            debit = data["amount"] if rate is None else money.convert_minor(
                data["amount"], data["currency"], account.currency, rate
            )
            balance = ws.account_balance(conn, account.id)
        title = f"Учесть расход {money.format_money(data['amount'], data['currency'])}"
        if data.get("comment"):
            title += f" ({esc(data['comment'])})"
        lines = [f"✍️ <b>{title}</b>", f"Со счёта «{esc(account.name)}»"]
        if account.currency != data["currency"]:
            lines.append(
                f"Спишется {money.format_money(debit, account.currency)} "
                f"(на счёте {money.format_money(balance, account.currency)})"
            )
        rows = [
            single("✅ Да, учесть", cb("exp:ok", ctx)),
            single("✏️ Комментарий", cb("exp:comment", ctx)),
            single("❌ Нет, отменить", cb("exp:cancel", ctx)),
        ]
        ctx.display(error_line(error) + "\n".join(lines), markup(*rows))


# --- Шаг: другая валюта ------------------------------------------------------ #
@step("expense:currency", "Расход: другая валюта")
class ExpenseCurrencyStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error) + "💱 Введите код валюты расхода тремя буквами, например USD или EUR.",
            markup(cancel_button(ctx), single("◀️ Назад", cb("exp:back", ctx))),
        )

    def handle(self, ctx: Context, text: str) -> None:
        try:
            code = current_api.validate_currency(text.strip())
        except current_api.InvalidCurrencyError as exc:
            show_step(ctx, error=str(exc))
            return
        ctx.go("expense:account", currency=code)
        show_step(ctx)


# --- Шаг: комментарий -------------------------------------------------------- #
@step("expense:comment", "Расход: комментарий")
class ExpenseCommentStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error) + "✏️ Введите комментарий к расходу — например «Обед» или «Такси».",
            markup(
                single("⏭ Без комментария", cb("exp:comment_skip", ctx)),
                single("◀️ Назад", cb("exp:back", ctx)),
            ),
        )

    def handle(self, ctx: Context, text: str) -> None:
        comment = money.clean_text(text, money.MAX_COMMENT_LENGTH)
        ctx.go(ctx.data.get("back") or "expense:account", comment=comment)
        show_step(ctx)


# --- Кнопки ------------------------------------------------------------------ #
def _in_expense_flow(ctx: Context, nonce: str) -> bool:
    return (
        ctx.state is not None
        and ctx.nonce == nonce
        and (ctx.step_name or "").startswith("expense:")
    )


@callback("exp")
def on_expense_button(ctx: Context, args: list[str]) -> None:
    action, nonce = args[0], args[-1]
    if action == "ok":
        if not ctx.matches("expense:confirm", nonce):
            ctx.stale()
            return
        _post_expense(ctx, nonce)
        return
    if not _in_expense_flow(ctx, nonce):
        ctx.stale()
        return
    if action == "acct":
        _choose_account(ctx, int(args[1]))
    elif action == "cancel":
        ctx.clear()
        ctx.show("Расход не учтён.", main_menu(has_trip=True))
    elif action == "currency":
        ctx.go("expense:currency")
        show_step(ctx)
    elif action == "rate":
        _request_rate(ctx)
    elif action == "comment":
        ctx.go("expense:comment", back=ctx.step_name)
        show_step(ctx)
    elif action == "comment_skip":
        ctx.go(ctx.data.get("back") or "expense:account", comment=None)
        show_step(ctx)
    elif action == "back":
        ctx.go(ctx.data.get("back") or "expense:account")
        show_step(ctx)
    else:
        ctx.answer()


def _request_rate(ctx: Context) -> None:
    """Запрашивает курс расходной валюты к домашней и сохраняет его для оценок."""
    data = ctx.data
    with runtime.get_db().read() as conn:
        trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
    ctx.answer(f"Запрашиваю курс {data['currency']} → {trip.home_currency}…")
    try:
        rate = runtime.get_api().rate(data["currency"], trip.home_currency)
    except current_api.APIError as exc:
        show_step(ctx, error=describe_api_error(exc))
        return
    with runtime.get_db().transaction() as conn:
        ws.save_rate(conn, trip.id, data["currency"], trip.home_currency, rate, ws.RATE_API)
    show_step(ctx)


def _choose_account(ctx: Context, account_id: int) -> None:
    with runtime.get_db().read() as conn:
        option = next((item for item in _options(ctx, conn) if item.account.id == account_id), None)
    if option is None:
        ctx.answer("Этот счёт больше не подходит для оплаты.", alert=True)
        show_step(ctx)
        return
    if not option.sufficient:
        ctx.answer(
            f"Недостаточно средств на «{option.account.name}»: есть "
            f"{money.format_money(option.balance, option.account.currency)}, нужно "
            f"{money.format_money(option.debit, option.account.currency)}. "
            "Выберите другой счёт или отмените.",
            alert=True,
        )
        show_step(ctx)
        return
    ctx.go("expense:confirm", account_id=account_id)
    show_step(ctx)


def _post_expense(ctx: Context, nonce: str) -> None:
    data = ctx.data
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            account = ws.require_account(conn, ctx.user.id, data.get("account_id"))
            rate = None
            if account.currency != data["currency"]:
                rate = ws.conversion_rate(conn, trip, data["currency"], account.currency)
            tx = ts.record_expense(
                conn,
                trip,
                account=account,
                amount_minor=data["amount"],
                currency=data["currency"],
                comment=data.get("comment"),
                rate=rate,
                idempotency_key=f"expense:{nonce}",
            )
            balance = ws.account_balance(conn, account.id)
            ctx.clear(conn)
    except (ts.TransactionError, ws.WalletError) as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    label = data.get("comment") or "Расход"
    text = f"✅ <b>Расход учтён</b>\n{esc(label)}: −{money.format_money(tx.amount, tx.currency)}"
    if tx.home_amount is not None and tx.currency != trip.home_currency:
        text += f" = −{money.format_money(tx.home_amount, trip.home_currency)}"
    text += f"\nСо счёта «{esc(account.name)}», остаток: {money.format_money(balance, account.currency)}"
    ctx.show(text, main_menu(has_trip=True))
