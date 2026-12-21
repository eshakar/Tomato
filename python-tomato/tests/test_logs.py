import json
import logging
import sys

from shared.logs import JsonFormatter


def test_exceptions_log_their_type_and_never_their_text() -> None:
    try:
        raise ConnectionError("password=canary-secret")
    except ConnectionError:
        record = logging.LogRecord("t", logging.ERROR, __file__, 1, "failed", (), sys.exc_info())
    line = JsonFormatter("gateway").format(record)
    assert "canary-secret" not in line
    assert json.loads(line)["error_type"] == "ConnectionError"
