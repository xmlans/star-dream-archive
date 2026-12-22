import json

import structlog

from btrixcloud.logger import EXCEPTION_RENDERER


def test_json_tracebacks_do_not_include_local_variables():
    def fail():
        secret_key = "PLAINTEXT-SECRET-VALUE-123"  # pylint: disable=unused-variable
        raise ValueError("boom")

    try:
        fail()
    except ValueError:
        event = EXCEPTION_RENDERER(None, "error", {"event": "x", "exc_info": True})

    dumped = json.dumps(event)
    assert "boom" in dumped and "fail" in dumped  # frames and message stay
    assert "PLAINTEXT-SECRET-VALUE-123" not in dumped
    assert "secret_key" not in dumped


def test_structlog_default_would_leak_locals():
    """Guards the premise of the test above."""

    def fail():
        secret_key = "PLAINTEXT-SECRET-VALUE-123"  # pylint: disable=unused-variable
        raise ValueError("boom")

    try:
        fail()
    except ValueError:
        event = structlog.processors.dict_tracebacks(
            None, "error", {"event": "x", "exc_info": True}
        )
    assert "PLAINTEXT-SECRET-VALUE-123" in json.dumps(event)
