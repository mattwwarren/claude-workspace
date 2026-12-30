"""Keep full cw-operator connection ids out of log output (#3979).

A connection id is all a caller needs to change that session's scope or marks,
and only its first :data:`~cw.models.subscription.SHORT_ID_LEN` characters are
ever logged. It travels in URLs (the SSE query, the registry route paths), so it
reaches log lines cw does not write: uvicorn's access log on the server, and on
the proxy the HTTP library's request line and the text of its errors.
"""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any

from cw.models.subscription import SHORT_ID_LEN

if TYPE_CHECKING:
    from collections.abc import Generator

# The value ends at a URL delimiter or where the surrounding log text resumes.
_VALUE_CHAR = r"""[^/?&#\s'"<>]"""
_CONNECTION_ID_IN_URL = re.compile(
    rf"(connection_id=|/operator/subscriptions/)"
    rf"({_VALUE_CHAR}{{{SHORT_ID_LEN}}}){_VALUE_CHAR}+"
)


def shorten_connection_ids(text: str) -> str:
    """*text* with every connection id in a URL cut to its short form."""
    return _CONNECTION_ID_IN_URL.sub(r"\1\2", text)


def shorten_arg(arg: object) -> object:
    """A log argument with its ids cut; *arg* itself when its text holds none.

    Non-strings are checked too, because an HTTP library logs URL objects.
    """
    with suppress(Exception):  # an unprintable argument is logging's to report
        text = str(arg)
        cut = shorten_connection_ids(text)
        if cut != text:
            return cut
    return arg


def _shorten_record(record: logging.LogRecord) -> None:
    """Cut ids from a record's message, arguments and traceback text."""
    if isinstance(record.args, tuple):
        record.args = tuple(shorten_arg(arg) for arg in record.args)
    with suppress(Exception):  # a bad format string is logging's to report
        # Catches what the arguments alone do not: a mapping, %r, the msg itself.
        message = record.getMessage()
        cut = shorten_connection_ids(message)
        if cut != message:
            record.msg, record.args = cut, ()
    if record.exc_info:
        text = logging.Formatter().formatException(record.exc_info)
        cut = shorten_connection_ids(text)
        if cut != text:
            # A formatter appends exc_text; without exc_info nothing re-renders it.
            record.exc_text, record.exc_info = cut, None


@contextmanager
def short_connection_ids_in_logs() -> Generator[None]:
    """Cut connection ids in every record this process creates, from any logger.

    A record factory, not a filter: a filter on one logger misses the records of
    its children, and the ids reach loggers cw does not own. A record that holds
    none is left as it was.
    """
    previous = logging.getLogRecordFactory()

    def _factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = previous(*args, **kwargs)
        _shorten_record(record)
        return record

    logging.setLogRecordFactory(_factory)
    try:
        yield
    finally:
        logging.setLogRecordFactory(previous)
