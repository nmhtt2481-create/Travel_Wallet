"""Запуск бота: журнал не раскрывает токен и ключ API, обработчики регистрируются."""

from __future__ import annotations

import io
import logging

import requests

import bot as bot_module
import config


TOKEN = "123456789:SECRET-TOKEN-OF-THE-BOT"
API_KEY = "SECRET-EXCHANGERATE-KEY"


def network_error_with_token() -> requests.exceptions.ConnectionError:
    """Исключение, каким его выдаёт requests при сбое отправки сообщения: в тексте — адрес с токеном."""
    return requests.exceptions.ConnectionError(
        "HTTPSConnectionPool(host='api.telegram.org', port=443): Max retries exceeded with url: "
        f"/bot{TOKEN}/sendMessage (Caused by NameResolutionError(...))"
    )


def test_formatter_redacts_secrets_in_traceback():
    """Дефект независимой проверки: токен бота попадал в журнал внутри трассировки исключения."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(bot_module.RedactingFormatter("%(levelname)s %(message)s", secrets=(TOKEN, API_KEY)))
    logger = logging.getLogger("test.redaction")
    old_handlers, old_propagate = logger.handlers[:], logger.propagate
    logger.addHandler(handler)
    logger.propagate = False
    try:
        try:
            raise network_error_with_token()
        except requests.exceptions.ConnectionError:
            logger.exception("Ошибка при обработке запроса")
        logger.info("Ключ %s отклонён, токен %s", API_KEY, TOKEN)
    finally:
        logger.handlers[:] = old_handlers
        logger.propagate = old_propagate
    text = stream.getvalue()
    assert "Traceback" in text and "ConnectionError" in text      # трассировка сохранена
    assert TOKEN not in text and API_KEY not in text
    assert "/bot***/sendMessage" in text


def test_formatter_without_secrets_leaves_records_untouched():
    formatter = bot_module.RedactingFormatter("%(message)s")
    assert formatter.format(logging.LogRecord("x", logging.INFO, "f", 1, "всё хорошо", None, None)) == "всё хорошо"


def test_setup_logging_installs_redacting_handlers(tmp_path, monkeypatch):
    captured: dict = {}
    monkeypatch.setattr(logging, "basicConfig", lambda **kwargs: captured.update(kwargs))
    monkeypatch.setattr(config, "bot_token", lambda: TOKEN)
    monkeypatch.setattr(config, "api_key", lambda: API_KEY)
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "LOG_PATH", tmp_path / "bot.log")
    library_logger = logging.getLogger("TeleBot")
    old_handlers = library_logger.handlers[:]
    try:
        bot_module.setup_logging()
        handlers = captured["handlers"]
        exc = network_error_with_token()
        record = logging.LogRecord("x", logging.ERROR, "f", 1, "Ошибка", None, (type(exc), exc, exc.__traceback__))
        for handler in handlers:
            assert isinstance(handler.formatter, bot_module.RedactingFormatter)
            assert TOKEN not in handler.formatter.format(record)
        assert TOKEN.encode() not in (tmp_path / "bot.log").read_bytes()
        # собственный обработчик библиотеки обходит затирание секретов — его больше нет
        assert library_logger.handlers == [] and library_logger.propagate
    finally:
        for handler in captured.get("handlers", []):
            handler.close()
        library_logger.handlers[:] = old_handlers


def test_create_bot_registers_private_handlers_only():
    application = bot_module.create_bot(TOKEN)
    message_handlers = application.message_handlers
    commands = {
        command
        for handler in message_handlers
        for command in handler["filters"].get("commands", [])
    }
    assert {"start", "help", "newtrip", "switch", "balance", "wallet", "history", "setrate", "exchange",
            "transfer", "topup", "cancel"} <= commands
    assert all(handler["filters"].get("chat_types") for handler in message_handlers)
    start_chats = [handler["filters"]["chat_types"] for handler in message_handlers
                   if "start" in handler["filters"].get("commands", [])]
    assert ["private"] in start_chats and ["group", "supergroup"] in start_chats
    assert application.callback_query_handlers[0]["filters"]["func"]("any callback data") is True
