"""Memory object streams that every test closes (#4350).

``anyio.create_memory_object_stream`` returns a send end and a receive end. A
test that keeps them past the function that made them, or hands them to a
helper that returns them, has no owner to close them, and CPython reports each
unclosed end as a ``ResourceWarning`` / unraisable exception. Under
``filterwarnings = ["error"]`` that fails the run.

Non-autouse: opt in by taking the ``memory_stream`` fixture. Stream pairs that
live and die inside one function need no fixture: use ``with send, recv:``.

The fixture's factory records every end it makes and closes them at teardown.
Closing an end twice is safe, so a test may also close one itself early.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Callable, Generator


@pytest.fixture
def memory_stream() -> Generator[Callable[[int], tuple[Any, Any]]]:
    """Yield a factory ``(max_buffer_size) -> (send, receive)``; close at teardown."""
    import anyio

    ends: list[Any] = []

    def _make(max_buffer_size: int) -> tuple[Any, Any]:
        send, receive = anyio.create_memory_object_stream[Any](max_buffer_size)
        ends.extend((send, receive))
        return send, receive

    yield _make
    for end in ends:
        end.close()
