"""Structured logging (DS0.12): one JSON object per line, or readable lines during development.

Call ``configure_logging()`` once in an entry point, never on import. Values passed as ``extra`` become
fields of the log line.
"""
import json
import logging
import os
from datetime import datetime, timezone

_STANDARD = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}


def _extras(record: logging.LogRecord) -> dict:
    return {key: value for key, value in vars(record).items() if key not in _STANDARD}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            **_extras(record),
        }
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False, default=str)


class PrettyFormatter(logging.Formatter):
    def __init__(self):
        super().__init__("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")

    def formatMessage(self, record: logging.LogRecord) -> str:
        extras = " ".join(f"{k}={json.dumps(v, ensure_ascii=False, default=str)}" for k, v in _extras(record).items())
        return f"{super().formatMessage(record)}  {extras}".rstrip()


def configure_logging(style: str | None = None) -> None:
    """Log to stderr as ``json`` (default) or ``pretty``; without ``style``, LOG_FORMAT decides."""
    style = style or os.environ.get("LOG_FORMAT", "json")
    formatters = {"json": JsonFormatter, "pretty": PrettyFormatter}
    if style not in formatters:
        raise ValueError(f"LOG_FORMAT must be json or pretty, not {style!r}")
    handler = logging.StreamHandler()
    handler.setFormatter(formatters[style]())
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
