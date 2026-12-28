"""Print a ticket comment for the caller to post (RFC 0028 D-2, #4605).

An operator command records its decision on the dev-queue row and posts
nothing. What a reader of the ticket should see is printed instead, ending with
the agent marker, so the session that ran the command posts it with its own
tracker tool and the text can never pass for operator-typed input.

:func:`removed_option` keeps a retired posting flag recognisable: a script that
still passes it fails and is told what the command does now.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from cw.gh import agent_marked_body

if TYPE_CHECKING:
    from collections.abc import Callable


def echo_comment_for_caller(body: str, *, heading: str) -> None:
    """Print *heading*, then *body* with the agent marker, last on stdout."""
    click.echo("")
    click.echo(heading)
    click.echo(agent_marked_body(body))


def removed_option[**P, R](
    flag: str, message: str
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """A hidden *flag* whose use is a usage error (exit 2) carrying *message*.

    Eager, so it is reported before any other option is checked and before the
    command body runs. The flag's value never reaches the command.
    """

    def _refuse(_ctx: click.Context, _param: click.Parameter, passed: bool) -> None:
        if passed:
            raise click.UsageError(message)

    return click.option(
        flag,
        is_flag=True,
        is_eager=True,
        hidden=True,
        expose_value=False,
        callback=_refuse,
    )
