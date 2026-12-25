"""Общий маршрут: регистрация обработчиков, команды, текст, кнопки и обработка ошибок.

Каждое обращение пользователя выполняется под его индивидуальной блокировкой,
поэтому одновременные сообщения и нажатия кнопок обрабатываются по очереди.
"""

from __future__ import annotations

import logging
from typing import Callable

import telebot

import currency_service as money
import runtime
import transaction_service as ts
import wallet_service as ws
from dialog import CALLBACKS, STEPS, Context, callback, esc, load_state, show_step, user_lock
from handlers import accounts, common, expenses, exchange, history, rates, settings, start, trips
from keyboards import BACK, main_menu, markup

logger = logging.getLogger(__name__)

SHORTCUTS: tuple[tuple[list[str], Callable[[Context], None]], ...] = (
    (["newtrip"], trips.start_creation),
    (["switch"], trips.show_trips),
    (["balance"], accounts.show_balance),
    (["wallet"], start.show_wallet),
    (["history"], history.show_history),
    (["setrate"], rates.start),
    (["exchange"], lambda ctx: exchange.start_flow(ctx, exchange.KIND_EXCHANGE)),
    (["transfer"], lambda ctx: exchange.start_flow(ctx, exchange.KIND_TRANSFER)),
    (["topup"], accounts.start_topup),
)


def register(bot: telebot.TeleBot) -> None:
    """Подключает к боту все обработчики; команды регистрируются раньше общего текстового."""
    start.register(bot, lambda m, h: run_command(bot, m, h))
    for commands, handler in SHORTCUTS:
        bot.register_message_handler(
            lambda m, h=handler: run_command(bot, m, h, reset=True),
            commands=commands,
            chat_types=["private"],
        )
    bot.register_message_handler(
        lambda m: run_command(bot, m, cmd_cancel), commands=["cancel"], chat_types=["private"]
    )
    bot.register_message_handler(
        lambda m: handle_text(bot, m),
        content_types=["text"],
        chat_types=["private"],
        func=lambda m: not (m.text or "").startswith("/"),
    )
    bot.register_message_handler(
        lambda m: handle_unknown_command(bot, m),
        content_types=["text"],
        chat_types=["private"],
        func=lambda m: (m.text or "").startswith("/"),
    )
    bot.register_message_handler(
        lambda m: handle_non_text(bot, m), chat_types=["private"], func=lambda m: m.content_type != "text"
    )
    bot.register_message_handler(
        lambda m: handle_non_private(bot, m), commands=["start", "help"], chat_types=["group", "supergroup"]
    )
    bot.register_callback_query_handler(lambda c: handle_callback(bot, c), func=lambda _: True)


# --- Сообщения --------------------------------------------------------------- #
def _context(bot: telebot.TeleBot, message: telebot.types.Message) -> Context | None:
    """Контекст пользователя для личного сообщения (``None`` — сообщение не для нас)."""
    telegram_user = message.from_user
    if telegram_user is None or message.chat.type != "private":
        return None
    with runtime.get_db().transaction() as conn:
        user = ws.get_or_create_user(conn, telegram_user.id, telegram_user.username)
        state = load_state(conn, telegram_user.id)
    return Context(bot, user, message=message, state=state)


def _run_private(bot: telebot.TeleBot, message: telebot.types.Message, work: Callable[[Context], None]) -> None:
    telegram_user = message.from_user
    if telegram_user is None or message.chat.type != "private":
        return
    with user_lock(telegram_user.id):
        try:
            ctx = _context(bot, message)
            if ctx is not None:
                work(ctx)
        except Exception as exc:
            _report(bot, message.chat.id, ctx=None, exc=exc)


def run_command(bot: telebot.TeleBot, message: telebot.types.Message, handler, *, reset: bool = False) -> None:
    """Выполняет команду; ``reset`` отбрасывает незавершённое действие."""
    def work(ctx: Context) -> None:
        if reset and ctx.state is not None:
            ctx.clear()
            ctx.send("ℹ️ Незавершённое действие отменено.")
        handler(ctx)

    _run_private(bot, message, work)


def cmd_cancel(ctx: Context) -> None:
    had_state = ctx.state is not None
    ctx.clear()
    if ctx.call is None and not had_state:
        ctx.send("Нечего отменять.", main_menu(has_trip=common.has_trips(ctx)))
        return
    start.show_home(ctx)


def handle_text(bot: telebot.TeleBot, message: telebot.types.Message) -> None:
    def work(ctx: Context) -> None:
        text = message.text or ""
        if ctx.state is None:
            expenses.start_from_text(ctx, text)
            return
        step_obj = STEPS.get(ctx.step_name or "")
        if step_obj is None:
            ctx.clear()
            ctx.send(
                "⚠️ Начатое действие не удалось восстановить. Откройте меню командой /start.",
                main_menu(has_trip=common.has_trips(ctx)),
            )
            return
        step_obj.handle(ctx, text)

    _run_private(bot, message, work)


def handle_unknown_command(bot: telebot.TeleBot, message: telebot.types.Message) -> None:
    def work(ctx: Context) -> None:
        command = (message.text or "").split()[0]
        ctx.send(f"Не знаю команду {esc(command)}. Справка: /help", markup(BACK))

    _run_private(bot, message, work)


def handle_non_text(bot: telebot.TeleBot, message: telebot.types.Message) -> None:
    def work(ctx: Context) -> None:
        ctx.send("Я понимаю текст. Отправьте сумму, например 100, чтобы записать расход.")

    _run_private(bot, message, work)


def handle_non_private(bot: telebot.TeleBot, message: telebot.types.Message) -> None:
    if message.chat.type in ("group", "supergroup"):
        bot.send_message(
            message.chat.id,
            "Я — личный кошелёк и работаю только в личных сообщениях. Напишите мне в личку.",
        )


# --- Кнопки ------------------------------------------------------------------ #
def handle_callback(bot: telebot.TeleBot, call: telebot.types.CallbackQuery) -> None:
    telegram_user = call.from_user
    if telegram_user is None:
        bot.answer_callback_query(call.id)
        return
    chat_id = getattr(getattr(getattr(call, "message", None), "chat", None), "id", None)
    with user_lock(telegram_user.id):
        ctx: Context | None = None
        try:
            with runtime.get_db().transaction() as conn:
                user = ws.get_or_create_user(conn, telegram_user.id, telegram_user.username)
                state = load_state(conn, telegram_user.id)
            ctx = Context(bot, user, call=call, state=state)
            message = getattr(call, "message", None)
            chat_type = getattr(getattr(message, "chat", None), "type", None)
            if chat_type is not None and chat_type != "private":
                ctx.answer("Я работаю только в личных сообщениях.", alert=True)
                return
            parts = (call.data or "").split(":")
            handler = CALLBACKS.get(parts[0]) if parts and parts[0] else None
            if handler is None:
                ctx.answer("Эта кнопка не действует. Откройте меню командой /start.", alert=True)
                return
            handler(ctx, parts[1:])
        except (ws.WalletError, ts.TransactionError, money.MoneyInputError) as exc:
            _report(bot, chat_id, ctx=ctx, exc=exc)
        except (IndexError, ValueError, OverflowError) as exc:
            # В данных кнопки не разбирается номер или не хватает поля: кнопка подделана
            # или осталась от старой версии бота. Это не сбой — пользователю достаточно подсказки.
            logger.warning("Кнопка с некорректными данными отклонена: %r (%s)", call.data, exc)
            if ctx is not None:
                ctx.answer("Эта кнопка не действует. Откройте меню командой /start.", alert=True)
        except Exception as exc:
            _report(bot, chat_id, ctx=ctx, exc=exc)
        finally:
            if ctx is not None:
                ctx.answer()


@callback("menu")
def on_menu(ctx: Context, args: list[str]) -> None:
    section = args[0] if args else "wallet"
    if section == "wallet":
        start.show_wallet(ctx)
    elif section == "balance":
        accounts.show_balance(ctx)
    elif section == "expenses":
        expenses.show_expenses(ctx)
    elif section == "exchange":
        exchange.start_flow(ctx, exchange.KIND_EXCHANGE)
    elif section == "transfer":
        exchange.start_flow(ctx, exchange.KIND_TRANSFER)
    elif section == "topup":
        accounts.start_topup(ctx)
    elif section == "rate":
        rates.start(ctx)
    elif section == "trips":
        trips.show_trips(ctx)
    elif section == "newtrip":
        trips.start_creation(ctx)
    elif section == "settings":
        settings.show_settings(ctx)
    elif section == "help":
        ctx.show(start.HELP_TEXT, markup(BACK))
    else:
        ctx.answer()


@callback("dlg")
def on_dialog(ctx: Context, args: list[str]) -> None:
    action = args[0] if args else ""
    if ctx.state is None:
        # диалог уже завершён: старая кнопка ничего не продолжает, но подсказывает, что делать дальше
        if action == "resume":
            ctx.answer("Начатое действие уже завершено.")
            start.show_home(ctx)
        else:
            cmd_cancel(ctx)
        return
    if len(args) > 1 and args[-1] != ctx.nonce:
        ctx.stale()                                            # кнопка принадлежит уже завершённому диалогу
        return
    if action == "resume":
        show_step(ctx)
        return
    cmd_cancel(ctx)


# --- Ошибки ------------------------------------------------------------------ #
def _report(bot, chat_id, *, ctx: Context | None, exc: Exception) -> None:
    """Сообщает пользователю о неудаче понятным текстом; подробность уходит в лог."""
    try:
        if isinstance(exc, (ws.WalletError, ts.TransactionError, money.MoneyInputError)):
            logger.info("Операция отклонена: %s", exc)
            if ctx is not None and ctx.call is not None:
                ctx.answer(str(exc), alert=True)
            elif ctx is not None:
                ctx.send(f"⚠️ {esc(exc)}")
            elif chat_id is not None:
                bot.send_message(chat_id, f"⚠️ {esc(exc)}", parse_mode="HTML")
            return
        logger.exception("Ошибка при обработке запроса")
        if ctx is not None and ctx.call is not None:
            ctx.answer("Что-то пошло не так", alert=True)
        if ctx is not None:
            ctx.send("⚠️ Что-то пошло не так. Откройте меню командой /start и повторите попытку.")
        elif chat_id is not None:
            bot.send_message(chat_id, "⚠️ Что-то пошло не так. Откройте меню командой /start и повторите попытку.")
    except Exception:
        logger.exception("Не удалось сообщить пользователю об ошибке")
