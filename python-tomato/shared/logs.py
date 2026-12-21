"""Single-line JSON logs. Callers log event names and safe fields, never bodies or secrets."""

import json
import logging
import sys
from datetime import UTC, datetime

from shared.redaction import redact_text


class JsonFormatter(logging.Formatter):
    def __init__(self, service: str) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "service": self._service,
            "logger": record.name,
            "event": redact_text(record.getMessage()),  # callers should not need this
        }
        if record.exc_info and record.exc_info[0]:
            # The type only: driver exception text can contain hosts, SQL and parameters.
            entry["error_type"] = record.exc_info[0].__name__
        return json.dumps(entry, ensure_ascii=False)


def configure_logging(service: str, level: str) -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(service))
    logging.basicConfig(level=level, handlers=[handler], force=True)
    # At DEBUG these print headers and bodies, including provider keys.
    for library in ("httpx", "httpcore", "hpack", "asyncpg", "sqlalchemy"):
        logging.getLogger(library).setLevel(logging.WARNING)
