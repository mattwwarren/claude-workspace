"""Connection ids never reach log output in full (#3979)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from cw._log_redaction import short_connection_ids_in_logs, shorten_connection_ids

if TYPE_CHECKING:
    from collections.abc import Callable

_FULL = "ab12cd34" + "e" * 24
_SHORT = "ab12cd34"
_URL = f"http://127.0.0.1:1/sse/operator/?connection_id={_FULL}"
_AT_URL = f"at {_URL}"
_LOGGER = "log-redaction-test.child"


class _Url:
    """Stands in for a library's URL object: the id shows only via ``str``."""

    def __str__(self) -> str:
        return _URL


class _Unprintable:
    def __str__(self) -> str:
        msg = "no text"
        raise RuntimeError(msg)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"/operator/subscriptions/{_FULL}", f"/operator/subscriptions/{_SHORT}"),
        (
            f"/operator/subscriptions/{_FULL}/marks",
            f"/operator/subscriptions/{_SHORT}/marks",
        ),
        (f"for url '{_URL}'\nmore", f"for url '{_URL[:-24]}'\nmore"),
        (f"?connection_id={_FULL}&x=1", f"?connection_id={_SHORT}&x=1"),
        (f'?connection_id={_FULL} "HTTP/1.1"', f'?connection_id={_SHORT} "HTTP/1.1"'),
        (f"?connection_id={_SHORT}", f"?connection_id={_SHORT}"),
        ("http://127.0.0.1:1/sse/pr?client=acme", None),
    ],
)
def test_shorten_connection_ids(text: str, expected: str | None) -> None:
    assert shorten_connection_ids(text) == (text if expected is None else expected)


@pytest.mark.parametrize(
    "emit",
    [
        pytest.param(lambda log: log.info("at %s", _URL), id="str-arg"),
        pytest.param(lambda log: log.info("at %s", _Url()), id="object-arg"),
        pytest.param(lambda log: log.info("at %(u)s", {"u": _URL}), id="mapping"),
        pytest.param(lambda log: log.info(_AT_URL), id="in-msg"),
        pytest.param(
            lambda log: log.info("at ?connection_id=%s", _FULL), id="split-msg-arg"
        ),
    ],
)
def test_record_of_any_logger_is_shortened(
    emit: Callable[[logging.Logger], None], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    with short_connection_ids_in_logs():
        emit(logging.getLogger(_LOGGER))

    [record] = caplog.records
    assert f"connection_id={_SHORT}" in record.getMessage()
    assert _FULL not in f"{record.msg} {record.args!r}"


def test_traceback_text_is_shortened(caplog: pytest.LogCaptureFixture) -> None:
    def _fail() -> None:
        raise ValueError(_URL)

    with short_connection_ids_in_logs():
        try:
            _fail()
        except ValueError:
            logging.getLogger(_LOGGER).exception("failed")

    [record] = caplog.records
    assert record.exc_info is None
    assert f"connection_id={_SHORT}" in logging.Formatter().format(record)
    assert _FULL not in str(record.exc_text)


def test_record_without_an_id_is_left_alone(caplog: pytest.LogCaptureFixture) -> None:
    def _fail() -> None:
        msg = "boom"
        raise ValueError(msg)

    arg = _Unprintable()
    log = logging.getLogger(_LOGGER)
    with short_connection_ids_in_logs():
        try:
            _fail()
        except ValueError:
            log.exception("%d of %s", 2, "three")
        # Below any handler's reach: an argument that cannot be printed.
        record = log.makeRecord(_LOGGER, logging.INFO, "f", 1, "%s", (arg,), None)

    [logged] = caplog.records
    assert logged.args == (2, "three")
    assert logged.exc_info is not None
    assert record.args == (arg,)


def test_factory_is_restored_on_exit() -> None:
    before = logging.getLogRecordFactory()
    with short_connection_ids_in_logs():
        assert logging.getLogRecordFactory() is not before
    assert logging.getLogRecordFactory() is before
