"""Счета: экран «Баланс», пополнение счёта и создание нового счёта."""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal

import currency_service as money
import current_api
import runtime
import transaction_service as ts
import wallet_service as ws
from api_client import describe_api_error
from database import parse_timestamp, utc_now
from dialog import Context, Step, callback, cancel_button, cb, error_line, esc, show_step, step
from handlers import common
from keyboards import main_menu, markup, single
from models import CARD, CASH, OTHER

CURRENCY_CODE_RE = re.compile(r"[A-Z]{3}")
#: Курс на экране «Баланс» считается свежим в течение часа: повторное нажатие старой
#: кнопки «Запросить курс» не обращается к сервису и не расходует квоту.
RATE_FRESHNESS = timedelta(hours=1)


# --- Экран «Баланс» ---------------------------------------------------------- #
def show_balance(ctx: Context, trip_id: int | None = None) -> None:
    with runtime.get_db().read() as conn:
        trip = ws.require_trip(conn, ctx.user.id, trip_id) if trip_id else ws.active_trip(conn, ctx.user)
        if trip is None:
            common.no_trip_screen(ctx)
            return
        summary = ws.summarize(conn, trip)
    home, destination = trip.home_currency, trip.destination_currency
    lines = [f"📊 <b>Баланс — {esc(trip.name)}</b>"]
    if trip.has_exchange:
        lines.append(f"Курс: 1 {destination} = {money.format_rate(trip.accounting_rate)} {home}")
    lines.append("")
    lines.append(f"По счетам (эквивалент в {home}):" if trip.has_exchange else "По счетам:")
    for view in summary.accounts:
        account = view.account
        line = f"• {esc(account.name)}: {money.format_money(view.balance, account.currency)}"
        if account.currency != home and view.balance:
            if view.home_value is not None:
                line += f" = {money.format_money(view.home_value, home)}"
            else:
                line += " — нет курса"
        lines.append(line)
    lines.append("")
    if trip.has_exchange:
        lines.append(f"В валюте назначения: <b>{money.format_money(summary.destination_total, destination)}</b>")
        if summary.home_on_accounts:
            # остаток в домашней валюте пересчитывается в валюту назначения по учётному курсу
            converted = money.convert_minor(
                summary.home_on_accounts, home, destination, Decimal(1) / trip.accounting_rate
            )
            lines.append(
                f"  в том числе {money.format_money(summary.home_on_accounts, home)} "
                f"≈ {money.format_money(converted, destination)}"
            )
        lines.append(f"Остаток в домашней валюте: {money.format_money(summary.home_on_accounts, home)}")
        total = f"Общая стоимость: <b>{money.format_money(summary.home_total, home)}</b>"
        if summary.unvalued:
            total += " (без учёта валют без курса)"
        lines.append(total)
    rows: list[tuple[str, str]] = []
    for currency in summary.unvalued:
        rows.append(single(f"🔁 Запросить курс {currency} → {home}", f"bal:rate:{currency}"))
    rows.append(("◀️ В меню", "menu"))
    ctx.show("\n".join(lines), markup(*rows))


@callback("bal")
def on_balance_button(ctx: Context, args: list[str]) -> None:
    if args[0] != "rate":
        ctx.answer()
        return
    currency = args[1]
    if CURRENCY_CODE_RE.fullmatch(currency) is None:
        ctx.answer("Эта кнопка не действует. Откройте меню командой /start.", alert=True)
        return
    saved = None
    with runtime.get_db().read() as conn:
        trip = ws.active_trip(conn, ctx.user)
        if trip is not None:
            saved = ws.latest_saved_rate(conn, trip.id, currency, trip.home_currency)
    if trip is None:
        common.no_trip_screen(ctx)
        return
    if saved is not None and utc_now() - parse_timestamp(saved[1]) < RATE_FRESHNESS:
        # кнопка осталась в старом сообщении, а курс уже известен — квоту API не тратим
        ctx.answer(f"Курс {currency} → {trip.home_currency} уже сохранён.")
        show_balance(ctx, trip.id)
        return
    ctx.answer(f"Запрашиваю курс {currency} → {trip.home_currency}…")
    try:
        rate = runtime.get_api().rate(currency, trip.home_currency)
    except current_api.APIError as exc:
        ctx.show(
            f"⚠️ {esc(describe_api_error(exc))}",
            markup(single("🔁 Повторить", f"bal:rate:{currency}"), ("◀️ Назад", "menu:balance")),
        )
        return
    with runtime.get_db().transaction() as conn:
        ws.save_rate(conn, trip.id, currency, trip.home_currency, rate, ws.RATE_API)
    show_balance(ctx, trip.id)


# --- Пополнение счёта -------------------------------------------------------- #
def start_topup(ctx: Context) -> None:
    wallet = common.load_wallet(ctx)
    if wallet is None:
        common.no_trip_screen(ctx)
        return
    ctx.begin("topup:account", trip_id=wallet.trip.id)
    show_step(ctx)


@step("topup:account", "Пополнение: выбор счёта")
class TopupAccountStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            accounts = ws.list_accounts(conn, trip.id)
            balances = ws.trip_balances(conn, trip.id)
        note = "" if accounts else "\nСчетов пока нет — создайте первый."
        rows = [
            (common.account_label(account, balances.get(account.id)), cb(f"top:acct:{account.id}", ctx))
            for account in accounts
        ]
        rows.append(("➕ Новый счёт", cb("top:new", ctx)))
        rows.append(cancel_button(ctx))
        ctx.display(
            error_line(error) + f"➕ <b>Пополнение счёта</b>\n\nНа какой счёт зачислить деньги?{note}",
            markup(*rows),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Выберите счёт кнопкой под сообщением.")


@step("topup:amount", "Пополнение: сумма")
class TopupAmountStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            account = ws.get_account(conn, ctx.user.id, ctx.data.get("account_id"))
        name = account.name if account else "счёт"
        currency = account.currency if account else ""
        ctx.display(
            error_line(error)
            + f"➕ <b>Пополнение «{esc(name)}»</b>\n\nВведите сумму в {currency}.",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        with runtime.get_db().read() as conn:
            account = ws.get_account(conn, ctx.user.id, ctx.data.get("account_id"))
        if account is None:
            ctx.go("topup:account")
            show_step(ctx)
            return
        try:
            amount = money.parse_amount(text, account.currency)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        ctx.go("topup:confirm", amount=amount)
        show_step(ctx)


@step("topup:confirm", "Пополнение: подтверждение")
class TopupConfirmStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            account = ws.get_account(conn, ctx.user.id, data.get("account_id"))
            if account is None:
                ctx.go("topup:account")
                show_step(ctx)
                return
            home_rate = ws.conversion_rate(conn, trip, account.currency, trip.home_currency)
        home = ""
        if home_rate is not None and account.currency != trip.home_currency:
            value = money.convert_minor(data["amount"], account.currency, trip.home_currency, home_rate)
            home = f" = {money.format_money(value, trip.home_currency)}"
        lines = [
            f"➕ <b>Пополнить «{esc(account.name)}»</b>",
            f"Сумма: <b>{money.format_money(data['amount'], account.currency)}</b>{home}",
        ]
        if data.get("comment"):
            lines.append(f"Комментарий: {esc(data['comment'])}")
        rows = [
            single("✅ Да, пополнить", cb("top:ok", ctx)),
            single("✏️ Комментарий", cb("top:comment", ctx)),
            single("❌ Отмена", cb("top:cancel", ctx)),
        ]
        ctx.display(error_line(error) + "\n".join(lines), markup(*rows))

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Подтвердите пополнение кнопкой под сообщением.")


@step("topup:comment", "Пополнение: комментарий")
class TopupCommentStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error) + "✏️ Введите комментарий — например «Перевод от родителей».",
            markup(single("⏭ Без комментария", cb("top:comment_skip", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        ctx.go("topup:confirm", comment=money.clean_text(text, money.MAX_COMMENT_LENGTH))
        show_step(ctx)


@callback("top")
def on_topup_button(ctx: Context, args: list[str]) -> None:
    action, nonce = args[0], args[-1]
    if ctx.state is None or ctx.nonce != nonce or not (ctx.step_name or "").startswith("topup:"):
        ctx.stale()
        return
    if action == "acct":
        with runtime.get_db().read() as conn:
            account = ws.get_account(conn, ctx.user.id, int(args[1]))
        if account is None:
            ctx.answer("Счёт не найден.", alert=True)
            show_step(ctx)
            return
        ctx.go("topup:amount", account_id=account.id)
        show_step(ctx)
    elif action == "new":
        start_new_account(ctx, return_state="topup:amount", id_key="account_id")
    elif action == "ok":
        if not ctx.matches("topup:confirm", nonce):
            ctx.stale()
            return
        _post_topup(ctx, nonce)
    elif action == "comment":
        ctx.go("topup:comment")
        show_step(ctx)
    elif action == "comment_skip":
        ctx.go("topup:confirm", comment=None)
        show_step(ctx)
    elif action == "cancel":
        ctx.clear()
        ctx.show("Пополнение отменено.", main_menu(has_trip=True))
    else:
        ctx.answer()


def _post_topup(ctx: Context, nonce: str) -> None:
    data = ctx.data
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            account = ws.require_account(conn, ctx.user.id, data.get("account_id"))
            tx = ts.record_topup(
                conn, trip, account=account, amount_minor=data["amount"],
                comment=data.get("comment"), idempotency_key=f"topup:{nonce}",
            )
            balance = ws.account_balance(conn, account.id)
            ctx.clear(conn)
    except (ts.TransactionError, ws.WalletError) as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    label = data.get("comment") or "Пополнение"
    ctx.show(
        f"✅ <b>Счёт пополнен</b>\n{esc(label)}: +{money.format_money(tx.amount, tx.currency)} "
        f"на «{esc(account.name)}»\nОстаток: {money.format_money(balance, account.currency)}",
        main_menu(has_trip=True),
    )


# --- Новый счёт -------------------------------------------------------------- #
def start_new_account(ctx: Context, *, return_state: str, id_key: str, currency: str | None = None) -> None:
    """Создание счёта внутри другого диалога; после создания — возврат к шагу ``return_state``."""
    with runtime.get_db().read() as conn:
        trip = ws.require_trip(conn, ctx.user.id, ctx.data["trip_id"])
    presets: list[str] = []
    for code in (trip.destination_currency, trip.home_currency):
        if code not in presets:
            presets.append(code)
    changes = dict(return_state=return_state, id_key=id_key, presets=presets, trip_id=trip.id)
    if currency:
        ctx.go("account:type", new_currency=currency, **changes)
    else:
        ctx.go("account:currency", **changes)
    show_step(ctx)


@step("account:currency", "Новый счёт: валюта")
class AccountCurrencyStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        rows = [
            (money.currency_label(currency), cb(f"acct:cur:{currency}", ctx)) for currency in ctx.data["presets"]
        ]
        rows.append(("✏️ Другая валюта (ввести код)", cb("acct:cur:any", ctx)))
        rows.append(cancel_button(ctx))
        ctx.display(
            error_line(error) + "➕ <b>Новый счёт</b>\n\nВыберите валюту счёта.",
            markup(*rows),
        )

    def handle(self, ctx: Context, text: str) -> None:
        _set_currency(ctx, text)


@step("account:currency_manual", "Новый счёт: код валюты")
class AccountCurrencyManualStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error) + "Введите код валюты тремя буквами, например USD.",
            markup(single("◀️ Назад", cb("acct:back", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        _set_currency(ctx, text)


def _set_currency(ctx: Context, text: str) -> None:
    try:
        code = current_api.validate_currency(text.strip())
    except current_api.InvalidCurrencyError as exc:
        show_step(ctx, error=str(exc))
        return
    ctx.go("account:type", new_currency=code)
    show_step(ctx)


@step("account:type", "Новый счёт: тип")
class AccountTypeStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        currency = ctx.data["new_currency"]
        rows = [
            ("💵 Наличные", cb("acct:type:cash", ctx)),
            ("💳 Банковская карта", cb("acct:type:card", ctx)),
            ("📦 Другое", cb("acct:type:other", ctx)),
        ]
        ctx.display(
            error_line(error) + f"➕ <b>Новый счёт в {currency}</b>\n\nЭто наличные, карта или что-то другое?",
            markup(rows, [("◀️ Назад", cb("acct:back", ctx)), cancel_button(ctx)]),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Выберите тип счёта кнопкой под сообщением.")


ACCOUNT_TYPE_CODES = {"cash": CASH, "card": CARD, "other": OTHER}


@step("account:name", "Новый счёт: название")
class AccountNameStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        default = money.default_account_name(ctx.data["new_type"], ctx.data["new_currency"])
        ctx.display(
            error_line(error)
            + f"➕ <b>Название счёта</b>\n\nВведите название или нажмите «По умолчанию» — «{esc(default)}».",
            markup(single("⏭ По умолчанию", cb("acct:name_skip", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        _create(ctx, text)


@callback("acct")
def on_account_button(ctx: Context, args: list[str]) -> None:
    action, nonce = args[0], args[-1]
    if ctx.state is None or ctx.nonce != nonce or not (ctx.step_name or "").startswith("account:"):
        ctx.stale()
        return
    if action == "cur":
        if args[1] == "any":
            ctx.go("account:currency_manual")
            show_step(ctx)
        else:
            ctx.go("account:type", new_currency=args[1])
            show_step(ctx)
    elif action == "back":
        ctx.go("account:currency")
        show_step(ctx)
    elif action == "type":
        ctx.go("account:name", new_type=ACCOUNT_TYPE_CODES[args[1]])
        show_step(ctx)
    elif action == "name_skip":
        _create(ctx, None)
    else:
        ctx.answer()


def _create(ctx: Context, name: str | None) -> None:
    data = ctx.data
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
            account = ws.create_account(
                conn, trip.id, name=name, account_type=data["new_type"], currency=data["new_currency"]
            )
    except ws.WalletError as exc:
        show_step(ctx, error=str(exc))
        return
    ctx.go(data["return_state"], **{data["id_key"]: account.id})
    show_step(ctx)
