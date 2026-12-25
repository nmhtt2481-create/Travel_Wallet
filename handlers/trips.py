"""Путешествия: создание, список, переключение, завершение, возобновление, переименование и удаление.

Создание идёт по шагам: название → страна отправления → страна назначения →
валюты → начальная сумма → курс → распределение средств по счетам →
подтверждение. Путешествие создаётся только после подтверждения; всё
незавершённое создание переживает перезапуск бота.

Завершение и удаление — необратимые действия: они подтверждаются отдельным
шагом диалога с одноразовым кодом, поэтому кнопка из старого сообщения ничего не делает.
"""

from __future__ import annotations

from decimal import Decimal

import currency_service as money
import current_api
import runtime
import transaction_service as ts
import wallet_service as ws
from api_client import describe_api_error, retry_allowed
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
from handlers import common, start
from keyboards import main_menu, markup, single, start_menu
from models import CARD, CASH
from wallet_service import NewAccount

DEFAULT_HISTORY_FILTER = "a.0.0.---"
CREATION_STEPS = frozenset({
    "trip:name", "trip:departure", "trip:destination", "trip:currencies", "trip:home_currency",
    "trip:dest_currency", "trip:initial_amount", "trip:rate", "trip:manual_rate", "trip:split_exchange",
    "trip:split_dest", "trip:split_home", "trip:confirm",
})
ROLE_LABELS = {"home": "Домашняя валюта", "dest": "Валюта назначения"}


def start_creation(ctx: Context) -> None:
    ctx.begin("trip:name")
    show_step(ctx)


def _has_exchange(data: dict) -> bool:
    return data["home_currency"] != data["dest_currency"]


# --- Шаги создания ----------------------------------------------------------- #
@step("trip:name", "Создание путешествия: название")
class NameStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error)
            + "🧳 <b>Новое путешествие</b>\n\nВведите название путешествия или нажмите «Пропустить» — "
            "тогда названием будет страна назначения.",
            markup(single("⏭ Пропустить", cb("tr:skip", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        name = money.clean_text(text, ws.MAX_TRIP_NAME)
        if not name:
            show_step(ctx, error="Название не может быть пустым.")
            return
        ctx.go("trip:departure", name=name)
        show_step(ctx)


def _ask_country(ctx: Context, error: str | None, title: str, question: str, example: str) -> None:
    ctx.display(
        error_line(error) + f"🌍 <b>{title}</b>\n\n{question}\n{example}",
        markup(cancel_button(ctx)),
    )


@step("trip:departure", "Создание путешествия: страна отправления")
class DepartureStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        _ask_country(
            ctx, error, "Страна отправления", "Откуда вы выезжаете?",
            "Введите название — например Россия или Kazakhstan — либо код страны: RU, KZ.",
        )

    def handle(self, ctx: Context, text: str) -> None:
        info = _resolve_country(ctx, text)
        if info is None:
            return
        ctx.go(
            "trip:destination",
            departure=info.country,
            home_currency=info.currency,
            home_candidates=list(info.currencies),
        )
        show_step(ctx)


@step("trip:destination", "Создание путешествия: страна назначения")
class DestinationStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        _ask_country(
            ctx, error, "Страна назначения", "Куда вы едете?",
            "Введите название — например Китай или Germany — либо код страны: CN, DE.",
        )

    def handle(self, ctx: Context, text: str) -> None:
        info = _resolve_country(ctx, text)
        if info is None:
            return
        ctx.go(
            "trip:currencies",
            destination=info.country,
            dest_currency=info.currency,
            dest_candidates=list(info.currencies),
        )
        show_step(ctx)


def _resolve_country(ctx: Context, text: str):
    try:
        return current_api.get_currency_by_country(text.strip())
    except current_api.UnknownCountryError:
        show_step(ctx, error="Не узнал страну. Введите название — например Россия или Китай — либо код: RU, CN.")
        return None


def _currency_text(data: dict, role: str) -> str:
    currency = data.get(f"{role}_currency")
    if currency:
        return money.currency_label(currency)
    candidates = data.get(f"{role}_candidates") or []
    if candidates:
        return "выберите: " + ", ".join(candidates)
    return "не определена — введите код валюты"


@step("trip:currencies", "Создание путешествия: валюты")
class CurrenciesStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        lines = [
            "🌍 <b>Валюты путешествия</b>",
            f"Страны: {esc(data['departure'])} → {esc(data['destination'])}",
            "",
            f"{ROLE_LABELS['home']}: {_currency_text(data, 'home')}",
            f"{ROLE_LABELS['dest']}: {_currency_text(data, 'dest')}",
        ]
        rows: list[tuple[str, str]] = [single("✅ Дальше", cb("tr:currencies_ok", ctx))]
        for role in ("home", "dest"):
            if data.get(f"{role}_currency"):
                continue
            for code in data.get(f"{role}_candidates") or []:
                rows.append(
                    single(f"{ROLE_LABELS[role]}: {money.currency_label(code)}", cb(f"tr:pick:{role}:{code}", ctx))
                )
        rows.append(
            (
                f"✏️ Домашняя: {data.get('home_currency') or 'изменить'}",
                cb("tr:edit:home", ctx),
            )
        )
        rows.append(
            (
                f"✏️ Назначения: {data.get('dest_currency') or 'изменить'}",
                cb("tr:edit:dest", ctx),
            )
        )
        ctx.display(error_line(error) + "\n".join(lines), markup(*rows))

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Валюта вводится после кнопки «изменить».")


class _CurrencyEntryStep(Step):
    """Ввод кода валюты с кнопками-кандидатами, если у страны несколько валют."""

    role = "home"

    def prompt(self, ctx: Context, error: str | None = None) -> None:
        candidates = ctx.data.get(f"{self.role}_candidates") or []
        rows = [single(money.currency_label(code), cb(f"tr:pick:{self.role}:{code}", ctx)) for code in candidates]
        rows.append(("◀️ Назад", cb("tr:currencies", ctx)))
        ctx.display(
            error_line(error)
            + f"✏️ {ROLE_LABELS[self.role]}: введите код валюты тремя буквами, например USD или EUR.",
            markup(*rows),
        )

    def handle(self, ctx: Context, text: str) -> None:
        try:
            code = current_api.validate_currency(text.strip())
        except current_api.InvalidCurrencyError as exc:
            show_step(ctx, error=str(exc))
            return
        _set_currency(ctx, self.role, code)


@step("trip:home_currency", "Создание путешествия: домашняя валюта")
class HomeCurrencyStep(_CurrencyEntryStep):
    role = "home"


@step("trip:dest_currency", "Создание путешествия: валюта назначения")
class DestCurrencyStep(_CurrencyEntryStep):
    role = "dest"


def _set_currency(ctx: Context, role: str, code: str) -> None:
    other = "dest" if role == "home" else "home"
    if ctx.data.get(f"{other}_currency"):
        ctx.go("trip:currencies", **{f"{role}_currency": code})
    else:
        ctx.go(f"trip:{other}_currency", **{f"{role}_currency": code})
    show_step(ctx)


@step("trip:initial_amount", "Создание путешествия: начальная сумма")
class InitialAmountStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        home = ctx.data["home_currency"]
        ctx.display(
            error_line(error)
            + f"💰 <b>Начальная сумма</b>\n\nСколько денег вы берёте в поездку? Введите сумму в {home}.",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        home = ctx.data["home_currency"]
        try:
            amount = money.parse_amount(text, home)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        ctx.go(
            "trip:rate", initial=amount, rate=None, rate_source=None, converted=None, error=None,
            loading=False, retry=True,
        )
        if not _has_exchange(ctx.data):
            ctx.patch(rate="1", rate_source="manual", converted=amount)
            _after_rate(ctx)
            return
        start_loading(ctx)
        show_step(ctx)
        _fetch_rate(ctx)


def _fetch_rate(ctx: Context) -> None:
    """Курс и результат конвертации начальной суммы — один запрос к сервису курсов."""
    data = ctx.data
    home, dest = data["home_currency"], data["dest_currency"]
    try:
        result = runtime.get_api().convert(money.from_minor(data["initial"], home), home, dest)
        rate = result.original_amount / result.converted_amount
        converted = money.to_minor(result.converted_amount, dest)
    except current_api.APIError as exc:
        ctx.patch(loading=False, error=describe_api_error(exc), retry=retry_allowed(exc))
        show_step(ctx)
        return
    ctx.patch(loading=False, rate=ws.rate_text(rate), rate_source="api", converted=converted, error=None)
    show_step(ctx)


@step("trip:rate", "Создание путешествия: курс")
class RateStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        interrupted_loading(ctx)
        data = ctx.data
        home, dest = data["home_currency"], data["dest_currency"]
        if is_loading(ctx):
            ctx.display("⏳ Запрашиваю курс у сервиса курсов…", markup(cancel_button(ctx)))
            return
        initial = money.format_money(data["initial"], home)
        if data.get("error"):
            text = (
                f"💱 <b>Курс {home} → {dest}</b>\n\nКурс не получен.\n"
                "Повторите запрос или введите курс вручную — например, по курсу местного обменника."
            )
            error = error or str(data["error"])
            buttons: list[tuple[str, str]] = []
            if data.get("retry", True):
                buttons.append(("🔁 Повторить запрос", cb("tr:rate_api", ctx)))
            buttons.append(("✏️ Ввести курс вручную", cb("tr:rate_manual", ctx)))
        else:
            source = "актуальный курс из сервиса курсов" if data.get("rate_source") == "api" else "введённый вами курс"
            text = (
                f"💱 <b>Курс {home} → {dest}</b>\n\n"
                f"1 {dest} = {money.format_rate(Decimal(data['rate']))} {home} — {source}\n"
                f"{initial} = {money.format_money(data['converted'], dest)}\n\n"
                "Принимаете курс?"
            )
            buttons = [
                ("✅ Принять курс", cb("tr:rate_ok", ctx)),
                ("✏️ Ввести свой курс", cb("tr:rate_manual", ctx)),
            ]
        buttons.append(cancel_button(ctx))
        ctx.display(error_line(error) + text, markup(*[single(*button) for button in buttons]))

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Принять или изменить курс можно кнопками под сообщением.")


@step("trip:manual_rate", "Создание путешествия: свой курс")
class ManualRateStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        home, dest = ctx.data["home_currency"], ctx.data["dest_currency"]
        ctx.display(
            error_line(error)
            + f"✏️ Введите курс: 1 {dest} = ? {home}\n"
            f"Например, по курсу местного обменника: за 1 {dest} отдают 12,8 {home}.",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        try:
            rate = money.parse_rate(text)
        except money.MoneyInputError as exc:
            show_step(ctx, error=str(exc))
            return
        data = ctx.data
        converted = money.to_minor(money.from_minor(data["initial"], data["home_currency"]) / rate, data["dest_currency"])
        ctx.patch(rate=ws.rate_text(rate), rate_source="manual", converted=converted, error=None)
        _after_rate(ctx)


def _after_rate(ctx: Context) -> None:
    """Курс принят — распределяем начальную сумму по счетам."""
    data = ctx.data
    if _has_exchange(data):
        ctx.go("trip:split_exchange")
    else:
        ctx.go("trip:split_dest", pool_dest=data["initial"], pool_home=0)
    show_step(ctx)


@step("trip:split_exchange", "Создание путешествия: распределение средств")
class SplitExchangeStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        home, dest = data["home_currency"], data["dest_currency"]
        initial = money.format_money(data["initial"], home)
        ctx.display(
            error_line(error)
            + f"💰 <b>Распределение средств</b>\n\n"
            f"Из {initial} какую часть обменять на {dest}?\n"
            f"Введите сумму в {home} или нажмите кнопку.",
            markup(
                single("Всё обменять", cb("tr:exchange_all", ctx)),
                single("Ничего не обменять", cb("tr:exchange_none", ctx)),
                cancel_button(ctx),
            ),
        )

    def handle(self, ctx: Context, text: str) -> None:
        home = ctx.data["home_currency"]
        amount = _parse_share(ctx, text, home, ctx.data["initial"])
        if amount is not None:
            _set_exchanged(ctx, amount)


def _parse_share(ctx: Context, text: str, currency: str, pool: int) -> int | None:
    """Доля от суммы: от 0 до ``pool``; при ошибке повторно показывает шаг с пояснением."""
    value = money.parse_number(text)
    if value is None or value < 0 or not money.fits_precision(value, currency):
        show_step(ctx, error=f"Не понял сумму. Введите число в {currency} больше нуля.")
        return None
    amount = money.to_minor(value, currency)
    if amount > pool:
        show_step(ctx, error=f"Это больше доступного: {money.format_money(pool, currency)}.")
        return None
    return amount


def _set_exchanged(ctx: Context, exchanged: int) -> None:
    data = ctx.data
    rate = Decimal(data["rate"])
    pool_dest = money.to_minor(money.from_minor(exchanged, data["home_currency"]) / rate, data["dest_currency"])
    ctx.go(
        "trip:split_dest",
        exchanged=exchanged,
        pool_dest=pool_dest,
        pool_home=data["initial"] - exchanged,
        dest_cash=None,
        home_cash=None,
    )
    _next_split(ctx)


def _next_split(ctx: Context) -> None:
    data = ctx.data
    if data["pool_dest"] > 0 and data.get("dest_cash") is None:
        ctx.go("trip:split_dest")
    elif data["pool_home"] > 0 and data.get("home_cash") is None:
        ctx.go("trip:split_home")
    else:
        ctx.go("trip:confirm")
    show_step(ctx)


class _SplitStep(Step):
    """Сколько из суммы оставить наличными — остальное уйдёт на карту."""

    which = "d"

    def prompt(self, ctx: Context, error: str | None = None) -> None:
        pool, currency = _pool(ctx.data, self.which)
        ctx.display(
            error_line(error)
            + f"💵 <b>Наличные или карта?</b>\n\n"
            f"{money.format_money(pool, currency)}: сколько из них наличными? Остальное — на банковскую карту.\n"
            "Введите сумму или нажмите кнопку.",
            markup(
                single("Всё наличными", cb(f"tr:cash_all:{self.which}", ctx)),
                single("Всё на карту", cb(f"tr:cash_card:{self.which}", ctx)),
                cancel_button(ctx),
            ),
        )

    def handle(self, ctx: Context, text: str) -> None:
        pool, currency = _pool(ctx.data, self.which)
        amount = _parse_share(ctx, text, currency, pool)
        if amount is not None:
            _set_cash(ctx, self.which, amount)


def _pool(data: dict, which: str) -> tuple[int, str]:
    if which == "d":
        return data["pool_dest"], data["dest_currency"]
    return data["pool_home"], data["home_currency"]


def _set_cash(ctx: Context, which: str, cash: int) -> None:
    key = "dest_cash" if which == "d" else "home_cash"
    ctx.patch(**{key: cash})
    _next_split(ctx)


@step("trip:split_dest", "Создание путешествия: наличные и карта")
class SplitDestStep(_SplitStep):
    which = "d"


@step("trip:split_home", "Создание путешествия: наличные и карта")
class SplitHomeStep(_SplitStep):
    which = "h"


def _account_specs(data: dict) -> list[NewAccount]:
    home, dest = data["home_currency"], data["dest_currency"]
    specs: list[NewAccount] = []
    pool_dest, pool_home = data.get("pool_dest", 0), data.get("pool_home", 0)
    if pool_dest > 0:
        cash = data.get("dest_cash") or 0
        if cash > 0:
            specs.append(NewAccount(f"Наличные {dest}", CASH, dest, cash))
        if pool_dest - cash > 0:
            specs.append(NewAccount(f"Карта {dest}", CARD, dest, pool_dest - cash))
    if pool_home > 0:
        cash = data.get("home_cash") or 0
        if cash > 0:
            specs.append(NewAccount(f"Наличные {home}", CASH, home, cash))
        if pool_home - cash > 0:
            specs.append(NewAccount(f"Карта {home}", CARD, home, pool_home - cash))
    return specs


@step("trip:confirm", "Создание путешествия: подтверждение")
class ConfirmStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        home, dest = data["home_currency"], data["dest_currency"]
        lines = [
            "🧳 <b>Проверьте путешествие</b>",
            f"Название: {esc(data.get('name') or data['destination'])}",
            f"Страны: {esc(data['departure'])} → {esc(data['destination'])}",
        ]
        if _has_exchange(data):
            source = "сервис курсов" if data.get("rate_source") == "api" else "введён вручную"
            lines += [
                f"Валюты: {home} → {dest}",
                f"Курс: 1 {dest} = {money.format_rate(Decimal(data['rate']))} {home} ({source})",
            ]
        else:
            lines.append(f"Валюта: {home}")
        lines.append(f"Начальная сумма: {money.format_money(data['initial'], home)}")
        lines.append("Счета:")
        for account in _account_specs(data):
            lines.append(f"• {account.name}: {money.format_money(account.balance, account.currency)}")
        ctx.display(
            error_line(error) + "\n".join(lines),
            markup(single("✅ Создать путешествие", cb("tr:create", ctx)), cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Подтвердите создание путешествия кнопкой под сообщением.")


def _create_trip(ctx: Context) -> None:
    data = ctx.data
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.create_trip(
                conn,
                ctx.user,
                name=data.get("name") or data["destination"],
                departure_country=data["departure"],
                destination_country=data["destination"],
                home_currency=data["home_currency"],
                destination_currency=data["dest_currency"],
                accounting_rate=Decimal(data["rate"]),
                rate_source=ws.RATE_API if data.get("rate_source") == "api" else ws.RATE_MANUAL,
                accounts=_account_specs(data),
            )
            ctx.clear(conn)
    except ws.WalletError as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    start.show_wallet(ctx, trip.id)


@callback("tr")
def on_creation_button(ctx: Context, args: list[str]) -> None:
    action, nonce = args[0], args[-1]
    if ctx.state is None or ctx.nonce != nonce or ctx.step_name not in CREATION_STEPS:
        ctx.stale()
        return
    if action == "skip":
        ctx.go("trip:departure", name=None)
        show_step(ctx)
    elif action == "currencies_ok":
        missing = next((role for role in ("home", "dest") if not ctx.data.get(f"{role}_currency")), None)
        ctx.go(f"trip:{missing}_currency" if missing else "trip:initial_amount")
        show_step(ctx)
    elif action == "currencies":
        ctx.go("trip:currencies")
        show_step(ctx)
    elif action == "edit":
        ctx.go(f"trip:{args[1]}_currency")
        show_step(ctx)
    elif action == "pick":
        try:
            code = current_api.validate_currency(args[2])
        except current_api.InvalidCurrencyError as exc:
            show_step(ctx, error=str(exc))
            return
        _set_currency(ctx, args[1], code)
    elif action == "rate_api":
        start_loading(ctx)
        show_step(ctx)
        _fetch_rate(ctx)
    elif action == "rate_manual":
        ctx.go("trip:manual_rate")
        show_step(ctx)
    elif action == "rate_ok":
        _after_rate(ctx)
    elif action == "exchange_all":
        _set_exchanged(ctx, ctx.data["initial"])
    elif action == "exchange_none":
        _set_exchanged(ctx, 0)
    elif action in ("cash_all", "cash_card"):
        pool, _ = _pool(ctx.data, args[1])
        _set_cash(ctx, args[1], pool if action == "cash_all" else 0)
    elif action == "create":
        if not ctx.matches("trip:confirm", nonce):
            ctx.stale()
            return
        _create_trip(ctx)
    elif action == "cancel":
        ctx.clear()
        ctx.show("Создание путешествия отменено.", main_menu(has_trip=common.has_trips(ctx)))
    else:
        ctx.answer()


# --- Список и управление путешествиями ---------------------------------------- #
def show_trips(ctx: Context) -> None:
    with runtime.get_db().read() as conn:
        trips = ws.list_trips(conn, ctx.user.id)
        current = ws.active_trip(conn, ctx.user)
        infos = [(trip, ws.summarize(conn, trip)) for trip in trips]
    if not trips:
        ctx.show("🧳 У вас пока нет путешествий. Создайте первое.", start_menu(has_trips=False))
        return
    lines = ["🧳 <b>Мои путешествия</b>", "Выберите путешествие, чтобы открыть его.", ""]
    rows: list[tuple[str, str]] = []
    for trip, summary in infos:
        is_current = current is not None and current.id == trip.id
        pair = f"{trip.home_currency} → {trip.destination_currency}" if trip.has_exchange else trip.home_currency
        status = "текущее" if is_current else ("завершено" if not trip.is_active else "активное")
        icon = "✅" if is_current else ("🏁" if not trip.is_active else "•")
        lines.append(
            f"{icon} <b>{esc(trip.name)}</b> — {esc(trip.destination_country)} · {pair} · "
            f"{money.format_money(summary.home_total, trip.home_currency)} · {status}"
        )
        rows.append(single(f"{icon} {trip.name}"[:64], f"trips:open:{trip.id}"))
    rows.append(single("➕ Создать путешествие", "menu:newtrip"))
    rows.append(("◀️ В меню", "menu"))
    ctx.show("\n".join(lines), markup(*rows))


def show_trip(ctx: Context, trip_id: int) -> None:
    try:
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip_id)
            summary = ws.summarize(conn, trip)
            current = ws.active_trip(conn, ctx.user)
            count = ts.count_transactions(conn, trip)
    except ws.NotFoundError:
        ctx.show("Путешествие не найдено.", markup(("◀️ К списку", "trips:list")))
        return
    if current and current.id == trip.id:
        status = " · ✅ текущее"
    elif not trip.is_active:
        status = " · 🏁 завершено"
    else:
        status = ""
    lines = [f"🧳 <b>{esc(trip.name)}</b>{status}", f"{esc(trip.departure_country)} → {esc(trip.destination_country)}"]
    if trip.has_exchange:
        lines += [
            f"Валюты: {trip.home_currency} → {trip.destination_currency}",
            f"Курс: 1 {trip.destination_currency} = {money.format_rate(trip.accounting_rate)} {trip.home_currency}",
            f"Остаток: {money.format_money(summary.home_total, trip.home_currency)} · "
            f"{money.format_money(summary.destination_total, trip.destination_currency)}",
        ]
    else:
        lines += [
            f"Валюта: {trip.home_currency}",
            f"Остаток: {money.format_money(summary.home_total, trip.home_currency)}",
        ]
    lines.append(f"Операций: {count}")
    rows: list[tuple[str, str]] = []
    if current is None or current.id != trip.id:
        if trip.is_active:
            rows.append(single("✅ Сделать текущим", f"trips:activate:{trip.id}"))
        else:
            rows.append(single("▶️ Возобновить", f"trips:resume:{trip.id}"))
    rows += [
        single("📜 История операций", f"hist:page:{trip.id}:1:{DEFAULT_HISTORY_FILTER}"),
        single("✏️ Переименовать", f"trips:rename:{trip.id}"),
    ]
    if trip.is_active:
        rows.append(single("🏁 Завершить путешествие", f"trips:finish:{trip.id}"))
    rows += [single("🗑 Удалить путешествие", f"trips:delete:{trip.id}"), ("◀️ Назад", "trips:list")]
    ctx.show("\n".join(lines), markup(*rows))


@step("trip:rename", "Переименование путешествия")
class RenameStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, ctx.data["trip_id"])
        ctx.display(
            error_line(error) + f"✏️ Введите новое название для «{esc(trip.name)}».",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        try:
            with runtime.get_db().transaction() as conn:
                trip = ws.require_trip(conn, ctx.user.id, ctx.data["trip_id"])
                ws.rename_trip(conn, trip, text)
        except ws.WalletError as exc:
            show_step(ctx, error=str(exc))
            return
        trip_id = ctx.data["trip_id"]
        ctx.clear()
        show_trip(ctx, trip_id)


@callback("trips")
def on_trips_button(ctx: Context, args: list[str]) -> None:
    action = args[0]
    if action == "list":
        show_trips(ctx)
        return
    if action in ("yes", "no"):
        _confirmation_answer(ctx, action, args[1] if len(args) > 1 else "")
        return
    trip_id = int(args[1])
    if action == "open":
        show_trip(ctx, trip_id)
        return
    try:
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip_id)
    except ws.NotFoundError:
        ctx.answer("Путешествие не найдено.", alert=True)
        show_trips(ctx)
        return
    if action == "activate":
        _switch(ctx, trip_id, activate=True)
    elif action == "resume":
        _switch(ctx, trip_id, activate=False)
    elif action in ("finish", "delete"):
        ctx.begin("trips:confirm", trip_id=trip.id, action=action)
        show_step(ctx)
    elif action == "rename":
        ctx.begin("trip:rename", trip_id=trip.id)
        show_step(ctx)
    else:
        ctx.answer()


CONFIRMATIONS = {
    "finish": (
        "🏁 <b>Завершить путешествие «{name}»?</b>\n"
        "Проводить операции в нём можно будет снова после возобновления.",
        "🏁 Да, завершить",
    ),
    "delete": (
        "🗑 <b>Удалить путешествие «{name}»?</b>\n"
        "Удалятся все его счета и история операций. Отменить удаление будет нельзя.",
        "🗑 Да, удалить",
    ),
}


@step("trips:confirm", "Подтверждение действия с путешествием")
class TripConfirmStep(Step):
    """Подтверждение завершения или удаления — шаг диалога с одноразовым кодом.

    Кнопка подтверждения действует, только пока открыт именно этот экран: нажатие
    в старом сообщении не завершит и не удалит путешествие повторно.
    """

    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        try:
            with runtime.get_db().read() as conn:
                trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
        except ws.NotFoundError:
            ctx.clear()
            ctx.show("Путешествие не найдено.", markup(("◀️ К списку", "trips:list")))
            return
        text, yes_label = CONFIRMATIONS[data["action"]]
        ctx.display(
            error_line(error) + text.format(name=esc(trip.name)),
            markup(single(yes_label, cb("trips:yes", ctx)), single("◀️ Назад", cb("trips:no", ctx))),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Подтвердите действие кнопкой под сообщением или нажмите «Назад».")


def _confirmation_answer(ctx: Context, action: str, nonce: str) -> None:
    if not ctx.matches("trips:confirm", nonce):
        ctx.stale()
        return
    trip_id = ctx.data["trip_id"]
    if action == "no":
        ctx.clear()
        show_trip(ctx, trip_id)
        return
    try:
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip_id)
    except ws.NotFoundError as exc:
        ctx.clear()
        ctx.answer(str(exc), alert=True)
        show_trips(ctx)
        return
    if ctx.data["action"] == "finish":
        _finish(ctx, trip)
    else:
        _delete(ctx, trip)


def _switch(ctx: Context, trip_id: int, activate: bool) -> None:
    try:
        with runtime.get_db().transaction() as conn:
            if activate:
                trip = ws.activate_trip(conn, ctx.user, trip_id)
            else:
                trip = ws.require_trip(conn, ctx.user.id, trip_id)
                ws.resume_trip(conn, ctx.user, trip)
    except ws.WalletError as exc:
        ctx.answer(str(exc), alert=True)
        show_trip(ctx, trip_id)
        return
    ctx.answer("Путешествие сделано текущим")
    start.show_wallet(ctx, trip.id)


def _finish(ctx: Context, trip) -> None:
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip.id)
            ws.finish_trip(conn, ctx.user, trip)
            ctx.clear(conn)
    except ws.WalletError as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    ctx.answer("Путешествие завершено")
    _after_finish_or_delete(ctx, f"🏁 Путешествие «{esc(trip.name)}» завершено. Его можно возобновить в «Мои путешествия».")


def _delete(ctx: Context, trip) -> None:
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip.id)
            ws.delete_trip(conn, ctx.user, trip)
            ctx.clear(conn)
    except ws.WalletError as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    ctx.answer("Путешествие удалено")
    _after_finish_or_delete(ctx, f"🗑 Путешествие «{esc(trip.name)}» удалено вместе со счетами и историей.")


def _after_finish_or_delete(ctx: Context, note: str) -> None:
    with runtime.get_db().read() as conn:
        has_current = ws.active_trip(conn, ctx.user) is not None
    ctx.show(note, main_menu(has_trip=has_current))
