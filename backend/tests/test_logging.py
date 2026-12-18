import json
import logging
import sys

from app.main import JsonLineFormatter


def test_exception_records_include_traceback():
    logger = logging.getLogger("superagent.test")
    try:
        raise RuntimeError("db exploded")
    except RuntimeError:
        record = logger.makeRecord(
            logger.name,
            logging.ERROR,
            __file__,
            1,
            "healthz database check failed",
            (),
            sys.exc_info(),
        )

    payload = json.loads(JsonLineFormatter().format(record))

    assert payload["msg"] == "healthz database check failed"
    assert "RuntimeError: db exploded" in payload["exc"]
    assert "Traceback (most recent call last)" in payload["exc"]
