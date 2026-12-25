"""История операций путешествия: список с фильтрами и пагинацией, карточка операции и её отмена.

Отмена выполняется обратной бухгалтерской операцией: исходная запись остаётся
в истории со статусом «отменено», а деньги возвращаются на счета. Подтверждение
отмены — отдельный шаг диалога с одноразовым кодом: кнопка «Да, отменить» из
старого сообщения не действует.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone

import runtime
import transaction_service as ts
import wallet_service as ws
from database import TIMESTAMP_FORMAT, day_start_utc, utc_now
from dialog import Context, Step, callback, cb, cancel_button, error_line, esc, show_step, step
from handlers import common, ops_text
from keyboards import markup, single
from models import EXCHANGE, EXPENSE, RATE_CHANGE, REVERSAL, TOPUP, TRANSFER, TX_POSTED

#: Код типа операции в токене фильтра → тип (``a`` — все).
TYPE_CODES = {"a": None, "e": EXPENSE, "p": TOPUP, "x": EXCHANGE, "t": TRANSFER, "r": REVERSAL, "c": RATE_CHANGE}
TYPE_FILTER_LABELS = {
    "a": "все", "e": "расходы", "p": "пополнения", "x": "обмены", "t": "переводы", "r": "отмены", "c": "курс",
}
#: Код периода в токене фильтра → подпись; свой период кодируется как ``kДДММГГГГ_ДДММГГГГ``.
PERIODS = {"0": "всё время", "d": "сегодня", "w": "за 7 дней", "m": "за 30 дней"}
CUSTOM_PERIOD_RE = re.compile(r"k(\d{8})_(\d{8})")
INPUT_PERIOD_RE = re.compile(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?\s*[-–—]\s*(\d{1,2})\.(\d{1,2})(?:\.(\d{4}))?")
CURRENCY_TOKEN_RE = re.compile(r"[A-Z]{3}")
DEFAULT_FILTER = "a.0.0.---"


@dataclass(frozen=True)
class Filters:
    """Фильтры истории; в кнопках передаются токеном ``тип.счёт.период.валюта``."""

    tx_type: str | None = None
    account_id: int | None = None
    period: str = "0"
    currency: str | None = None

    def encode(self) -> str:
        type_code = next(code for code, value in TYPE_CODES.items() if value == self.tx_type)
        return f"{type_code}.{self.account_id or 0}.{self.period}.{self.currency or '---'}"

    @classmethod
    def decode(cls, token: str) -> "Filters | None":
        """Фильтры из токена кнопки; ``None``, если токен составлен неверно."""
        parts = token.split(".")
        if len(parts) != 4:
            return None
        type_code, account, period, currency = parts
        currency = None if currency == "---" else currency
        if (
            type_code not in TYPE_CODES
            or not account.isdigit()
            or not _valid_period(period)
            or (currency is not None and CURRENCY_TOKEN_RE.fullmatch(currency) is None)
        ):
            return None
        return cls(TYPE_CODES[type_code], int(account) or None, period, currency)


def _valid_period(period: str) -> bool:
    return period in PERIODS or CUSTOM_PERIOD_RE.fullmatch(period) is not None


def _stamp(moment: datetime) -> str:
    return moment.strftime(TIMESTAMP_FORMAT)


def period_bounds(period: str, utc_offset_minutes: int) -> dict[str, str]:
    """Границы периода в UTC; дни считаются в часовом поясе пользователя."""
    if period == "0":
        return {}
    if period == "d":
        return {"since": ts.day_start_string(utc_offset_minutes)}
    now = utc_now()
    if period == "w":
        return {"since": _stamp(day_start_utc(utc_offset_minutes, now - timedelta(days=6)))}
    if period == "m":
        return {"since": _stamp(day_start_utc(utc_offset_minutes, now - timedelta(days=29)))}
    match = CUSTOM_PERIOD_RE.fullmatch(period)
    assert match is not None
    first = datetime.strptime(match.group(1), "%Y%m%d")
    last = datetime.strptime(match.group(2), "%Y%m%d") + timedelta(days=1)
    shift = timedelta(minutes=utc_offset_minutes)
    return {
        "since": _stamp(first.replace(tzinfo=timezone.utc) - shift),
        "until": _stamp(last.replace(tzinfo=timezone.utc) - shift - timedelta(microseconds=1)),
    }


def parse_period(text: str, utc_offset_minutes: int) -> str | None:
    """Период из сообщения вида «01.12.2026-10.12.2026» (год можно опустить)."""
    match = INPUT_PERIOD_RE.fullmatch(text.strip())
    if match is None:
        return None
    year = (utc_now() + timedelta(minutes=utc_offset_minutes)).year
    start_day, start_month, start_year, end_day, end_month, end_year = match.groups()
    try:
        first = datetime(int(start_year or year), int(start_month), int(start_day))
        last = datetime(int(end_year or year), int(end_month), int(end_day))
    except ValueError:
        return None
    if first > last:
        return None
    return f"k{first:%Y%m%d}_{last:%Y%m%d}"


def period_label(period: str, utc_offset_minutes: int) -> str:
    if period in PERIODS:
        return PERIODS[period]
    match = CUSTOM_PERIOD_RE.fullmatch(period)
    assert match is not None
    shift = timedelta(minutes=utc_offset_minutes)
    first = datetime.strptime(match.group(1), "%Y%m%d") + shift
    last = datetime.strptime(match.group(2), "%Y%m%d") + shift
    return f"{first:%d.%m.%Y}–{last:%d.%m.%Y}"


# --- Список ------------------------------------------------------------------ #
def show_history(ctx: Context, trip_id: int | None = None, page: int = 1, token: str = DEFAULT_FILTER) -> None:
    """Экран истории: строка фильтров, страница операций, кнопки навигации."""
    filters = Filters.decode(token) or Filters()
    token = filters.encode()
    try:
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip_id) if trip_id else ws.active_trip(conn, ctx.user)
            if trip is None:
                common.no_trip_screen(ctx)
                return
            where = period_bounds(filters.period, ctx.user.utc_offset_minutes)
            query = dict(tx_type=filters.tx_type, account_id=filters.account_id, currency=filters.currency, **where)
            total = ts.count_transactions(conn, trip, **query)
            pages = max(1, -(-total // ts.HISTORY_PAGE_SIZE))
            page = min(max(1, page), pages)
            items = ts.list_transactions(
                conn, trip, limit=ts.HISTORY_PAGE_SIZE, offset=(page - 1) * ts.HISTORY_PAGE_SIZE, **query
            )
            names = ws.account_names(conn, trip.id)
            entries = {tx.id: ts.ledger_entries(conn, tx.id) for tx in items if tx.transaction_type == REVERSAL}
    except ws.NotFoundError:
        ctx.show("Путешествие не найдено.", markup(("◀️ В меню", "menu")))
        return
    account = "все" if filters.account_id is None else names.get(filters.account_id, "счёт")
    period = period_label(filters.period, ctx.user.utc_offset_minutes)
    lines = [
        f"📜 <b>История — {esc(trip.name)}</b>",
        f"Операций: {total} · страница {page}/{pages}",
        f"Тип: {TYPE_FILTER_LABELS[token[0]]} · Счёт: {esc(account)} · Период: {period} · "
        f"Валюта: {esc(filters.currency or 'все')}",
    ]
    if not items:
        lines.append("Операций по этим условиям нет — измените фильтры.")
    rows: list[tuple[str, str]] = []
    for tx in items:
        label = ops_text.short_line(tx, trip, names, entries.get(tx.id), compact=True)
        if tx.is_reversed and tx.transaction_type != REVERSAL:
            label = f"↩ {label}"
        rows.append(single(label[:60], f"hist:view:{tx.id}:{trip.id}:{page}:{token}"))
    navigation: list[tuple[str, str]] = []
    if page > 1:
        navigation.append(("◀️", f"hist:page:{trip.id}:{page - 1}:{token}"))
    if page < pages:
        navigation.append(("▶️", f"hist:page:{trip.id}:{page + 1}:{token}"))
    if navigation:
        rows.append(navigation)
    rows += [
        ("🔽 Фильтры", f"hist:filters:{trip.id}:{token}"),
        ("◀️ В меню", "menu"),
    ]
    ctx.show("\n".join(lines), markup(*rows))


# --- Фильтры ----------------------------------------------------------------- #
def _show_filter_menu(ctx: Context, trip_id: int, token: str) -> None:
    rows = [
        ("🔽 Тип операции", f"hist:ft:{trip_id}:{token}"),
        ("🔽 Счёт", f"hist:fa:{trip_id}:{token}"),
        ("🔽 Период", f"hist:fp:{trip_id}:{token}"),
        ("🔽 Валюта", f"hist:fc:{trip_id}:{token}"),
        ("◀️ Назад", f"hist:page:{trip_id}:1:{token}"),
    ]
    ctx.show("🔽 <b>Фильтры истории</b>\nВыберите, что изменить.", markup(*rows))


def _show_filter_chooser(ctx: Context, trip_id: int, token: str, field: str) -> None:
    """Экран выбора одного фильтра: пары «подпись, код» → кнопки применения."""
    with runtime.get_db().read() as conn:
        trip = ws.require_trip(conn, ctx.user.id, trip_id)
        if field == "t":
            title = "Тип операции"
            items = [(label, code) for code, label in TYPE_FILTER_LABELS.items()]
        elif field == "a":
            title = "Счёт"
            items = [("все", "0")] + [(a.name, str(a.id)) for a in ws.list_accounts(conn, trip.id)]
        elif field == "p":
            title = "Период"
            items = [(label, code) for code, label in PERIODS.items()]
        else:
            title = "Валюта"
            items = [("все", "---")] + [(currency, currency) for currency in ws.trip_currencies(conn, trip)]
    rows = [single(f"{title}: {label}"[:60], f"hist:set:{field}:{code}:{trip_id}:{token}") for label, code in items]
    if field == "p":
        rows.append(single("Период: свой…", f"hist:custom:{trip_id}:{token}"))
    rows.append(("◀️ Назад", f"hist:page:{trip_id}:1:{token}"))
    ctx.show(f"🔽 Фильтр: <b>{title}</b>", markup(*rows))


def _apply_filter(ctx: Context, field: str, value: str, trip_id: int, token: str) -> None:
    filters = Filters.decode(token) or Filters()
    changes: dict = {}
    if field == "t":
        changes["tx_type"] = TYPE_CODES.get(value)
    elif field == "a":
        changes["account_id"] = int(value) or None
    elif field == "p":
        changes["period"] = value
    elif field == "c":
        changes["currency"] = None if value == "---" else value
    show_history(ctx, trip_id, 1, replace(filters, **changes).encode())


@step("hist:period", "История: свой период")
class PeriodStep(Step):
    def prompt(self, ctx: Context, error: str | None = None) -> None:
        ctx.display(
            error_line(error) + "📅 Введите период: 01.12.2026-10.12.2026 (год можно опустить).",
            markup(cancel_button(ctx)),
        )

    def handle(self, ctx: Context, text: str) -> None:
        period = parse_period(text, ctx.user.utc_offset_minutes)
        if period is None:
            show_step(ctx, error="Не понял период. Пример: 01.12.2026-10.12.2026.")
            return
        data = ctx.data
        filters = replace(Filters.decode(data["token"]) or Filters(), period=period)
        trip_id = data["trip_id"]
        ctx.clear()
        show_history(ctx, trip_id, 1, filters.encode())


# --- Карточка операции и отмена ---------------------------------------------- #
def _can_undo(tx, trip) -> bool:
    return tx.status == TX_POSTED and tx.transaction_type in ts.REVERSIBLE_TYPES and trip.is_active


def show_transaction(ctx: Context, tx_id: int, trip_id: int, page: int, token: str) -> None:
    """Карточка операции с кнопкой отмены, если операцию ещё можно отменить."""
    back = ("◀️ К списку", f"hist:page:{trip_id}:{page}:{token}")
    try:
        with runtime.get_db().read() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip_id)
            tx = ts.get_transaction(conn, trip, tx_id)
            if tx is None:
                raise ws.NotFoundError("Операция не найдена.")
            entries = ts.ledger_entries(conn, tx.id)
            names = ws.account_names(conn, trip.id)
    except ws.NotFoundError as exc:
        ctx.show(esc(str(exc)), markup(back))
        return
    rows: list[tuple[str, str]] = []
    if _can_undo(tx, trip):
        rows.append(single("↩️ Отменить операцию", f"hist:undo:{tx.id}:{trip.id}:{page}:{token}"))
    rows.append(back)
    lines = ops_text.full_lines(tx, trip, names, entries, ctx.user.utc_offset_minutes)
    ctx.show("\n".join(lines), markup(*rows))


@step("hist:undo", "Отмена операции")
class UndoConfirmStep(Step):
    """Подтверждение отмены: шаг диалога с одноразовым кодом.

    Кнопка «Да, отменить» действует, только пока открыт именно этот экран, поэтому
    её повторное нажатие в старом сообщении не отменяет другую операцию.
    """

    def prompt(self, ctx: Context, error: str | None = None) -> None:
        data = ctx.data
        try:
            with runtime.get_db().read() as conn:
                trip = ws.require_trip(conn, ctx.user.id, data["trip_id"])
                tx = ts.get_transaction(conn, trip, data["tx_id"])
                if tx is None or not _can_undo(tx, trip):
                    raise ws.NotFoundError("Эту операцию уже нельзя отменить.")
                names = ws.account_names(conn, trip.id)
        except ws.NotFoundError as exc:
            ctx.clear()
            ctx.show(esc(str(exc)), markup(("◀️ В меню", "menu:history")))
            return
        note = (
            ""
            if tx.transaction_type == RATE_CHANGE
            else "\nДеньги вернутся на счета обратной проводкой; запись об операции сохранится."
        )
        ctx.display(
            error_line(error) + f"↩️ <b>Отменить операцию?</b>\n{ops_text.short_line(tx, trip, names)}{note}",
            markup(single("✅ Да, отменить", cb("hist:ux", ctx)), single("◀️ Назад", cb("hist:uno", ctx))),
        )

    def handle(self, ctx: Context, text: str) -> None:
        show_step(ctx, error="Подтвердите отмену кнопкой под сообщением или нажмите «Назад».")


def _ask_undo(ctx: Context, tx_id: int, trip_id: int, page: int, token: str) -> None:
    ctx.begin("hist:undo", tx_id=tx_id, trip_id=trip_id, page=page, token=token)
    show_step(ctx)


def _undo(ctx: Context, nonce: str) -> None:
    if not ctx.matches("hist:undo", nonce):
        ctx.stale()
        return
    data = ctx.data
    tx_id, trip_id, page, token = data["tx_id"], data["trip_id"], data["page"], data["token"]
    try:
        with runtime.get_db().transaction() as conn:
            trip = ws.require_trip(conn, ctx.user.id, trip_id)
            reversal = ts.reverse_transaction(conn, trip, tx_id)
            entries = ts.ledger_entries(conn, reversal.id)
            ctx.clear(conn)
    except (ts.TransactionError, ws.WalletError) as exc:
        ctx.answer(str(exc), alert=True)
        show_step(ctx)
        return
    ctx.show(
        f"✅ <b>Операция отменена</b>\n{esc(ops_text.reversal_summary(reversal, entries, trip))}",
        markup(("◀️ К списку", f"hist:page:{trip_id}:{page}:{token}")),
    )


@callback("hist")
def on_history_button(ctx: Context, args: list[str]) -> None:
    action = args[0]
    if action == "page":
        show_history(ctx, int(args[1]), int(args[2]), args[3])
    elif action == "filters":
        _show_filter_menu(ctx, int(args[1]), args[2])
    elif action in ("ft", "fa", "fp", "fc"):
        _show_filter_chooser(ctx, int(args[1]), args[2], action[1])
    elif action == "set":
        _apply_filter(ctx, args[1], args[2], int(args[3]), args[4])
    elif action == "custom":
        ctx.begin("hist:period", trip_id=int(args[1]), token=args[2])
        show_step(ctx)
    elif action == "view":
        show_transaction(ctx, int(args[1]), int(args[2]), int(args[3]), args[4])
    elif action == "undo":
        _ask_undo(ctx, int(args[1]), int(args[2]), int(args[3]), args[4])
    elif action == "ux":
        _undo(ctx, args[1] if len(args) > 1 else "")
    elif action == "uno":
        if ctx.matches("hist:undo", args[1] if len(args) > 1 else ""):
            data = ctx.data
            ctx.clear()
            show_transaction(ctx, data["tx_id"], data["trip_id"], data["page"], data["token"])
        else:
            ctx.stale()
    else:
        ctx.answer()
