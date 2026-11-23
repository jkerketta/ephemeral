"""App logging configuration (R7)."""

import json
import logging
import sys

from app import main
from app.config import Settings


def test_app_info_logs_enabled_and_reach_handler() -> None:
    log = logging.getLogger("app.routers.webhook")
    assert log.isEnabledFor(logging.INFO)
    app_logger = logging.getLogger("app")
    assert app_logger.handlers
    records: list[logging.LogRecord] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            records.append(record)

    grab = Grab()
    app_logger.addHandler(grab)
    try:
        log.info("hello")
    finally:
        app_logger.removeHandler(grab)
    assert records and records[0].getMessage() == "hello"


def test_json_format_and_invalid_level() -> None:
    try:
        main.configure_logging(Settings(log_level="bogus", log_format="json"))
        app_logger = logging.getLogger("app")
        assert app_logger.level == logging.INFO
        fmt = app_logger.handlers[0].formatter
        try:
            raise ValueError("x")
        except ValueError:
            rec = logging.LogRecord(
                "app.x", logging.ERROR, __file__, 1, "m %s", ("a",), sys.exc_info()
            )
        out = json.loads(fmt.format(rec))
        assert out["msg"] == "m a" and out["level"] == "ERROR"
        assert out["logger"] == "app.x" and "ValueError" in out["exc"]
        rec.exc_info = None
        assert json.loads(fmt.format(rec))["exc"] is None
    finally:
        main.configure_logging(Settings())
