"""Диалоговый движок: состояние пользователя, шаги диалога и маршрут callback-кнопок.

Состояние диалога хранится в таблице ``user_states`` и переживает перезапуск
бота: после старта пользователь продолжает с того же шага. Финансовые
операции подтверждаются кнопкой с одноразовым ``nonce``; подтверждение
выполняется в одной транзакции вместе с очисткой состояния, поэтому повторное
нажатие той же кнопки не списывает деньги второй раз.

Все обработчики одного пользователя выполняются последовательно под
индивидуальной блокировкой — одновременные действия не мешают друг другу.
"""

from __future__ import annotations

import html
import json
import logging
import secrets
import threading
from dataclasses import dataclass
from typing import Any, Callable

import telebot.types

import runtime
import wallet_service
from database import now_str
from keyboards import menu_only

logger = logging.getLogger(__name__)

#: Запас до лимита Telegram в 4096 символов после разбора разметки.
MAX_MESSAGE_LENGTH = 3950


@dataclass(frozen=True)
class DialogState:
    telegram_id: int
    name: str
    data: dict[str, Any]


# --- Хранение состояния ----------------------------------------------------- #
def load_state(conn: Any, telegram_id: int) -> DialogState | None:
    row = conn.execute(
        "SELECT current_state, state_data FROM user_states WHERE telegram_id = ?", (telegram_id,)
    ).fetchone()
    if row is None:
        return None
    try:
        data = json.loads(row["state_data"])
    except ValueError:
        data = {}
    return DialogState(telegram_id, row["current_state"], data if isinstance(data, dict) else {})


def save_state(conn: Any, telegram_id: int, name: str, data: dict[str, Any]) -> None:
    conn.execute(
        """INSERT INTO user_states (telegram_id, current_state, state_data, updated_at)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(telegram_id) DO UPDATE SET
               current_state = excluded.current_state,
               state_data = excluded.state_data,
               updated_at = excluded.updated_at""",
        (telegram_id, name, json.dumps(data, ensure_ascii=False), now_str()),
    )


def clear_state(conn: Any, telegram_id: int) -> None:
    conn.execute("DELETE FROM user_states WHERE telegram_id = ?", (telegram_id,))


# --- Шаги диалога ----------------------------------------------------------- #
class Step:
    """Один шаг диалога: что показать (``prompt``) и как обработать текст (``handle``).

    ``prompt`` должен уметь восстановить экран только по данным состояния —
    это используется после перезапуска бота и при нажатии «Продолжить».
    """

    name: str = ""
    title: str = ""

    def prompt(self, ctx: "Context", error: str | None = None) -> None:
        raise NotImplementedError

    def handle(self, ctx: "Context", text: str) -> None:
        show_step(ctx, error="Здесь нужно воспользоваться кнопками под сообщением.")


STEPS: dict[str, Step] = {}


def step(name: str, title: str) -> Callable[[type[Step]], type[Step]]:
    """Регистрирует класс шага диалога под именем ``name``."""

    def decorator(cls: type[Step]) -> type[Step]:
        instance = cls()
        instance.name = name
        instance.title = title
        STEPS[name] = instance
        return cls

    return decorator


def show_step(ctx: "Context", error: str | None = None) -> None:
    step_obj = STEPS.get(ctx.step_name or "")
    if step_obj is None:  # состояние повредилось или осталось от старой версии — начинаем заново
        ctx.clear()
        ctx.show("⚠️ Не удалось продолжить начатое действие. Откройте меню заново.", menu_only())
        return
    step_obj.prompt(ctx, error)


def error_line(error: str | None) -> str:
    return f"⚠️ {esc(error)}\n\n" if error else ""


# --- Маршрут callback-кнопок ------------------------------------------------ #
CALLBACKS: dict[str, Callable[["Context", list[str]], None]] = {}


def callback(prefix: str) -> Callable[[Callable[["Context", list[str]], None]], Callable[["Context", list[str]], None]]:
    """Регистрирует обработчик кнопок с данными вида ``prefix:action:...``."""

    def decorator(func: Callable[["Context", list[str]], None]) -> Callable[["Context", list[str]], None]:
        CALLBACKS[prefix] = func
        return func

    return decorator


def cb(action: str, ctx: "Context | None") -> str:
    """Данные кнопки текущего диалога: ``action:nonce``."""
    nonce = ctx.nonce if ctx is not None else None
    return f"{action}:{nonce}" if nonce else action


def cancel_button(ctx: "Context") -> tuple[str, str]:
    """Кнопка «Отмена» с nonce диалога: кнопка старого экрана не отменит новый диалог."""
    return ("❌ Отмена", cb("dlg:cancel", ctx))


# --- Ожидание ответа сервиса ------------------------------------------------- #
def start_loading(ctx: "Context", /, **changes: Any) -> None:
    """Помечает шаг: идёт запрос к сервису курсов.

    Отметка привязана к текущему запуску бота. Если бот перезапустится, пока идёт
    запрос, экран «Запрашиваю курс…» уже никогда не обновится сам — поэтому после
    перезапуска шаг считается прерванным и предлагает повторить запрос.
    """
    ctx.patch(loading=True, loader=runtime.instance_id(), **changes)


def is_loading(ctx: "Context") -> bool:
    """``True``, только если запрос курса действительно выполняется этим же запуском бота."""
    return bool(ctx.data.get("loading")) and ctx.data.get("loader") == runtime.instance_id()


def interrupted_loading(ctx: "Context") -> bool:
    """``True``, если запрос курса был прерван перезапуском; сбрасывает отметку ожидания."""
    if not ctx.data.get("loading") or is_loading(ctx):
        return False
    ctx.patch(loading=False, error="Запрос курса прерван перезапуском бота.", retry=True)
    return True


# --- Блокировки пользователей ------------------------------------------------ #
_locks_guard = threading.Lock()
_locks: dict[int, threading.Lock] = {}


def user_lock(telegram_id: int) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(telegram_id)
        if lock is None:
            lock = threading.Lock()
            _locks[telegram_id] = lock
        return lock


# --- Контекст обработчика ---------------------------------------------------- #
def esc(value: Any) -> str:
    """Экранирует пользовательский текст для HTML-разметки Telegram."""
    return html.escape(str(value), quote=False)


def _fit(text: str) -> str:
    return text if len(text) <= MAX_MESSAGE_LENGTH else text[: MAX_MESSAGE_LENGTH - 1] + "…"


def _message_id(result: Any) -> int | None:
    return getattr(result, "message_id", None)


class Context:
    """Данные текущего обращения пользователя: бот, пользователь, сообщение или кнопка, состояние."""

    def __init__(
        self,
        bot: Any,
        user: wallet_service.User,
        *,
        message: telebot.types.Message | None = None,
        call: telebot.types.CallbackQuery | None = None,
        state: DialogState | None = None,
    ) -> None:
        self.bot = bot
        self.user = user
        self.message = message
        self.call = call
        self.state = state
        self.callback_answered = False

    # --- адресация --------------------------------------------------------- #
    @property
    def chat_id(self) -> int | None:
        source = self.message if self.message is not None else getattr(self.call, "message", None)
        return getattr(getattr(source, "chat", None), "id", None)

    @property
    def data(self) -> dict[str, Any]:
        return self.state.data if self.state is not None else {}

    @property
    def step_name(self) -> str | None:
        return self.state.name if self.state is not None else None

    @property
    def nonce(self) -> str | None:
        return self.data.get("nonce")

    # --- состояние --------------------------------------------------------- #
    def reload_user(self, conn: Any) -> None:
        self.user = wallet_service.get_or_create_user(conn, self.user.telegram_id, self.user.username)

    def _save(self, name: str, data: dict[str, Any], conn: Any = None, /) -> None:
        if conn is not None:
            save_state(conn, self.user.telegram_id, name, data)
        else:
            with runtime.get_db().transaction() as own:
                save_state(own, self.user.telegram_id, name, data)
        self.state = DialogState(self.user.telegram_id, name, data)

    def begin(self, name: str, /, **changes: Any) -> None:
        """Начинает новый диалог с одноразовым ``nonce`` для его кнопок."""
        self.go(name, nonce=secrets.token_hex(6), prompt=None, **changes)

    def go(self, name: str, /, **changes: Any) -> None:
        """Переходит к шагу ``name``, дополняя данные диалога."""
        data = dict(self.data)
        data.update(changes)
        self._save(name, data)

    def patch(self, **changes: Any) -> None:
        """Обновляет данные текущего шага."""
        if self.state is None:
            raise RuntimeError("Нет активного диалога.")
        self.go(self.state.name, **changes)

    def clear(self, conn: Any = None) -> None:
        if conn is not None:
            clear_state(conn, self.user.telegram_id)
        else:
            with runtime.get_db().transaction() as own:
                clear_state(own, self.user.telegram_id)
        self.state = None

    def matches(self, step_name: str, nonce: str | None) -> bool:
        """Кнопка принадлежит текущему шагу текущего диалога (защита от повторного нажатия)."""
        return self.state is not None and self.step_name == step_name and self.nonce == nonce

    def stale(self) -> None:
        """Сообщает, что нажатая кнопка относится к уже завершённому экрану.

        Такая кнопка ничего не делает: повторное подтверждение не списывает деньги,
        а «Отмена» старого диалога не трогает новый.
        """
        self.answer(
            "Это сообщение уже неактуально — действие не выполнено повторно. "
            "Откройте меню командой /start.",
            alert=True,
        )

    # --- вывод ------------------------------------------------------------- #
    def answer(self, text: str | None = None, alert: bool = False) -> None:
        if self.call is not None and not self.callback_answered:
            try:
                self.bot.answer_callback_query(self.call.id, text=text, show_alert=alert)
            except Exception as exc:  # ответ на callback мог устареть
                logger.debug("Не удалось ответить на callback: %s", type(exc).__name__)
            self.callback_answered = True

    def send(self, text: str, kb: Any = None) -> Any:
        chat_id = self.chat_id
        if chat_id is None:
            return None
        return self.bot.send_message(chat_id, _fit(text), reply_markup=kb, parse_mode="HTML")

    def edit(self, text: str, kb: Any = None) -> bool:
        """Редактирует сообщение, к которому была нажата кнопка. ``False`` — если это невозможно."""
        message = getattr(self.call, "message", None) if self.call is not None else None
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        message_id = getattr(message, "message_id", None)
        if not chat_id or not message_id:
            return False
        try:
            self.bot.edit_message_text(_fit(text), chat_id, message_id, reply_markup=kb, parse_mode="HTML")
            return True
        except Exception as exc:
            if "message is not modified" in str(exc).lower():
                return True
            logger.info("Не удалось отредактировать сообщение %s: %s", message_id, type(exc).__name__)
            return False

    def prompt(self, text: str, kb: Any = None) -> None:
        """Заменяет предыдущий вопрос бота новым сообщением."""
        old = self.data.get("prompt")
        if old and self.chat_id is not None:
            try:
                self.bot.delete_message(self.chat_id, old)
            except Exception:
                pass
        sent = self.send(text, kb)
        self.patch(prompt=_message_id(sent))

    def display(self, text: str, kb: Any = None) -> None:
        """Показывает экран шага: редактирует сообщение после нажатия кнопки, иначе заменяет вопрос."""
        if self.call is not None and self.edit(text, kb):
            message_id = getattr(getattr(self.call, "message", None), "message_id", None)
            if message_id:
                self.patch(prompt=message_id)
            return
        self.prompt(text, kb)

    def show(self, text: str, kb: Any = None) -> None:
        """Показывает итоговый экран: редактирует сообщение после кнопки, иначе отправляет новое."""
        if not (self.call is not None and self.edit(text, kb)):
            self.send(text, kb)
