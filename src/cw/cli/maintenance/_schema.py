"""``cw schema``: inspect the Pydantic model and stage-output schemas."""

from __future__ import annotations

import json

import click

from cw.cli._base import main
from cw.executor import ClaudeNativeExecutor
from cw.models import Stage, StageExecutorConfig
from cw.schema import REGISTRY, format_json, format_tldr


@main.group()
def schema() -> None:
    """Inspect Pydantic model schemas for AutoDevResult, TicketTask, Session."""


@schema.command(name="list")
@click.option("--json", "as_json", is_flag=True, help="Output as JSON array.")
def schema_list(as_json: bool) -> None:
    """List available schema names."""
    names = sorted(REGISTRY)
    if as_json:
        click.echo(json.dumps(names))
    else:
        for name in names:
            click.echo(name)


@schema.command(name="show")
@click.argument("name")
@click.option(
    "--format",
    "fmt",
    default="tldr",
    type=click.Choice(["json", "tldr"]),
    show_default=True,
    help="Output format. 'json' is raw model_json_schema() (no envelope).",
)
def schema_show(name: str, fmt: str) -> None:
    """Show schema for NAME.

    \b
    Available schemas: auto-dev-result, bindings, harness-capabilities,
    pr-channel-event, review-engine-manifest, review-engine-summary,
    review-history, review-verdict, session, ticket-task, ticket-view.

    --format=json outputs raw model_json_schema() with no cw_version or
    other envelope.  --format=tldr (default) outputs a compact human-
    readable field table plus enum tables for Status / Tier fields.
    """
    if name not in REGISTRY:
        available = ", ".join(sorted(REGISTRY))
        msg = f"Unknown schema {name!r}. Available: {available}"
        raise click.UsageError(msg)
    model_cls = REGISTRY[name]
    if fmt == "json":
        click.echo(format_json(model_cls))
    else:
        click.echo(format_tldr(model_cls))


@schema.command(name="stage-output")
@click.argument("stage")
def schema_stage_output(stage: str) -> None:
    """Show the sentinel JSON schema for STAGE.

    STAGE must be one of: harden, plan, impl, review, finalize.
    # Why: bridge — every stage returns the AutoDevResult contract until
    # per-stage models land (RFC 0005, post-A3)
    """
    try:
        stage_enum = Stage(stage)
    except ValueError as exc:
        valid = ", ".join(s.value for s in Stage)
        msg = f"Unknown stage {stage!r}. Valid stages: {valid}"
        raise click.UsageError(msg) from exc
    executor = ClaudeNativeExecutor(config=StageExecutorConfig())
    schema_dict = executor.stage_sentinel_schema(stage_enum)
    click.echo(json.dumps(schema_dict, indent=2))
