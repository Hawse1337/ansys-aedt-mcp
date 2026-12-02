# -*- coding: utf-8 -*-
"""Generic physics pre-registration gate for builder runs.

The guard cannot know a project's electromagnetics.  It can, however, require
that the caller pre-registered a *physics contract* before asking for a solve:

  band, mechanisms, predictions, invariants, falsification tests

and that the contract is tied to the builder/design/project when those fields
are provided.  The contract is deliberately transport-neutral JSON so a project
can fill it from its own calculators, notebooks or agent skill.

Policy is operator-owned:
  * ``AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT=1`` enables the requirement, or
  * ``physics_gate.local.json`` next to the guard with ``{"require": true}``.

The contract is looked up next to the run output:
  ``<outdir>/physics_contract.json``
  ``<outdir>/_physics/physics_contract.json``
  ``<outdir>/../physics_contract.json``
  ``<outdir>/../_physics/physics_contract.json``

This is an evidence gate, not a physics checker: it rejects missing/incomplete
contracts, not incorrect predictions.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

CONTRACT_NAME = "physics_contract.json"
POLICY_NAME = "physics_gate.local.json"
MAX_BYTES = 2 * 1024 * 1024
REQUIRED_KEYS = (
    "schema_version",
    "case_id",
    "band_ghz",
    "mechanisms",
    "predictions",
    "invariants",
    "falsification_tests",
)


class PhysicsGateError(ValueError):
    """Missing, incomplete, or mismatched physics contract."""


def guard_root() -> Path:
    return Path(__file__).resolve().parent.parent


def policy_path() -> Path:
    override = os.environ.get("AEDT_GUARD_PHYSICS_GATE_POLICY", "").strip()
    return Path(override).expanduser() if override else guard_root() / POLICY_NAME


def requirement(builder_id: str | None = None) -> tuple[bool, str]:
    """Return (required, reason), env overriding the local policy file.

    A local policy may limit the requirement to named builders:
    ``{"require": true, "builders": ["lens_disk_v6", "feed_v8"]}``.
    """
    env = os.environ.get("AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True, "AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT"
    if env in {"0", "false", "no", "off"}:
        return False, "AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT"
    path = policy_path()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False, "policy-unreadable"
        if isinstance(data, dict) and data.get("require") is True:
            selected = data.get("builders")
            if isinstance(selected, list) and builder_id not in selected:
                return False, "policy-builder-not-selected"
            return True, str(data.get("reason") or str(path))
    return False, "disabled"


def candidate_paths(outdir: str | Path) -> list[Path]:
    out = Path(outdir).resolve()
    return [
        out / CONTRACT_NAME,
        out / "_physics" / CONTRACT_NAME,
        out.parent / CONTRACT_NAME,
        out.parent / "_physics" / CONTRACT_NAME,
    ]


def find_contract(outdir: str | Path) -> Path | None:
    for path in candidate_paths(outdir):
        if path.is_file():
            return path
    return None


def _nonempty(value: Any) -> bool:
    return isinstance(value, (list, dict, str)) and bool(value)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_contract(path: str | Path) -> dict[str, Any]:
    file = Path(path)
    if not file.is_file():
        raise PhysicsGateError("physics contract not found: %s" % file)
    try:
        if file.stat().st_size > MAX_BYTES:
            raise PhysicsGateError("physics contract is unreasonably large: %s" % file)
        data = json.loads(file.read_text(encoding="utf-8"))
    except PhysicsGateError:
        raise
    except (OSError, ValueError) as exc:
        raise PhysicsGateError("cannot parse physics contract %s: %r" % (file, exc)) from exc
    if not isinstance(data, dict):
        raise PhysicsGateError("physics contract must be a JSON object")
    return data


def validate_contract(
    data: dict[str, Any],
    *,
    builder_id: str | None = None,
    design: str | None = None,
    project_sha256: str | None = None,
) -> dict[str, Any]:
    missing = [key for key in REQUIRED_KEYS if key not in data]
    if missing:
        raise PhysicsGateError("physics contract missing keys: %s" % ", ".join(missing))
    try:
        version = int(data.get("schema_version"))
    except (TypeError, ValueError):
        raise PhysicsGateError("schema_version must be an integer")
    if version != 1:
        raise PhysicsGateError("unsupported physics contract schema_version: %s" % version)
    if not str(data.get("case_id") or "").strip():
        raise PhysicsGateError("case_id must be a non-empty string")
    band = data.get("band_ghz")
    if (
        not isinstance(band, (list, tuple))
        or len(band) != 2
        or not all(type(v) in (int, float) and v > 0 for v in band)
        or float(band[0]) >= float(band[1])
    ):
        raise PhysicsGateError("band_ghz must be [low, high] positive numbers")
    if not _nonempty(data.get("mechanisms")):
        raise PhysicsGateError("mechanisms must be a non-empty object")
    if not _nonempty(data.get("predictions")):
        raise PhysicsGateError("predictions must be non-empty (pre-register them)")
    if not _nonempty(data.get("invariants")):
        raise PhysicsGateError("invariants must be a non-empty list")
    if not _nonempty(data.get("falsification_tests")):
        raise PhysicsGateError("falsification_tests must be a non-empty list")
    for key, expected in (
        ("builder_id", builder_id),
        ("design", design),
        ("project_sha256", project_sha256),
    ):
        if expected and data.get(key) and str(data.get(key)) != str(expected):
            raise PhysicsGateError(
                "physics contract %s mismatch: contract=%r request=%r"
                % (key, data.get(key), expected)
            )
    return dict(data)


def check_for_run(
    outdir: str | Path,
    *,
    builder_id: str | None = None,
    design: str | None = None,
    project_sha256: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Return (contract, metadata) or raise when required and missing/invalid."""
    required, reason = requirement(builder_id)
    path = find_contract(outdir)
    if path is None:
        if required:
            raise PhysicsGateError(
                "physics contract is required by %s but no %s was found next to %s "
                "(expected <outdir>/physics_contract.json or its parent)."
                % (reason, CONTRACT_NAME, Path(outdir))
            )
        return None, {"required": False, "reason": reason}
    data = load_contract(path)
    validate_contract(
        data,
        builder_id=builder_id,
        design=design,
        project_sha256=project_sha256,
    )
    return data, {
        "required": required,
        "reason": reason,
        "path": str(path),
        "sha256": _sha256(path),
        "case_id": data.get("case_id"),
        "band_ghz": data.get("band_ghz"),
    }
