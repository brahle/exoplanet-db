"""Versioned exoplanet-candidates dossier contracts.

The publisher keeps one JSON Schema per contract version and tells consumers to validate a
record against the file matching its `schema_version` and to reject unknown versions rather
than substitute a current schema (docs/schema.md). The files in candidate_contracts/ are
copied unchanged from brahle/exoplanet-candidates at the commit in SOURCE.json, with their
SHA-256; a new upstream version needs a new copy here before its records are ingested.
"""

from __future__ import annotations

import hashlib
import json
from functools import cache
from importlib import resources
from typing import Any

from jsonschema import Draft202012Validator

KNOWN_CANDIDATE_SCHEMAS = ("1.0", "1.1", "1.2", "1.3", "1.4")


class ContractError(ValueError):
    """A dossier that declares an unknown contract or does not satisfy its declared one."""


def _contracts_dir():
    return resources.files("exoplanet_db.schemas") / "candidate_contracts"


@cache
def contract_source() -> dict[str, Any]:
    """The pinned upstream commit and file hashes, verified against the packaged files."""
    lock = json.loads((_contracts_dir() / "SOURCE.json").read_text(encoding="utf-8"))
    for name, expected in lock["files"].items():
        actual = hashlib.sha256((_contracts_dir() / name).read_bytes()).hexdigest()
        if actual != expected:
            raise ContractError(f"{name}: packaged schema hash {actual} != pinned {expected}")
    return lock


@cache
def _validator(version: str) -> Draft202012Validator:
    contract_source()
    schema = json.loads(
        (_contracts_dir() / f"candidate-{version}.schema.json").read_text(encoding="utf-8")
    )
    return Draft202012Validator(schema)


def validate_candidate(raw: Any) -> str:
    """Validate a candidate.json against the contract it declares. Returns that version.

    Every contract requires schema_version, so a record without one is rejected rather than
    assumed to be 1.0.
    """
    if not isinstance(raw, dict):
        raise ContractError("candidate.json is not a JSON object")
    version = raw.get("schema_version")
    if version not in KNOWN_CANDIDATE_SCHEMAS:
        raise ContractError(
            f"unknown candidate schema_version {version!r}; known: "
            + ", ".join(KNOWN_CANDIDATE_SCHEMAS)
        )
    errors = sorted(_validator(version).iter_errors(raw), key=lambda e: [str(p) for p in e.path])
    if errors:
        first = errors[0]
        where = "/".join(str(p) for p in first.path) or "(root)"
        raise ContractError(
            f"does not satisfy candidate schema {version} at {where}: {first.message[:300]}"
            + (f" (+{len(errors) - 1} more)" if len(errors) > 1 else "")
        )
    return version
