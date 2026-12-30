"""Reading the review sign-off attestation out of a cw-context (#3040, #4209).

The helpers ``cw review attestation check``, ``cw review signoff`` and
``cw review check-approval`` (under ``large_tier_release: attestation``) share.
A leaf: it imports no command module, so the commands can all import it without
a cycle. The attestation in a context is a worker-writable claim; the client
config is cw-owned.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import yaml

from cw.config import get_client
from cw.exceptions import CwError
from cw.models.review_attestation import REVIEW_ATTESTATION_KEY

if TYPE_CHECKING:
    from cw.models import ClientConfig

#: The first cw-context schema carrying ``queue_metadata.review_attestation``.
MIN_ATTESTATION_CONTEXT_SCHEMA = 20


def live_client(name: str | None) -> ClientConfig | None:
    """The live client config, or None when unnamed, unknown or unreadable.

    ``yaml.YAMLError`` (a ``clients.yaml`` syntax error) is caught with the
    config errors, so an unparseable file reads as no client (fail closed)
    rather than crashing the one-line verdict.
    """
    if name is None:
        return None
    try:
        return get_client(name)
    except (CwError, OSError, ValueError, yaml.YAMLError):
        return None


def attestation_schema_ok(context: dict[str, object]) -> bool:
    """True when *context*'s schema version can carry an attestation."""
    schema = context.get("schema_version")
    return (
        isinstance(schema, int)
        and not isinstance(schema, bool)
        and schema >= MIN_ATTESTATION_CONTEXT_SCHEMA
    )


def raw_attestation(context: dict[str, object]) -> object:
    """The unparsed ``queue_metadata.review_attestation`` value, or None."""
    metadata = context.get("queue_metadata")
    return metadata.get(REVIEW_ATTESTATION_KEY) if isinstance(metadata, dict) else None
