"""Shared approval receipt conventions for the guard and standalone desktop app."""
import re


TERMINAL_STATUSES = {"approved", "denied", "cancelled", "expired", "superseded"}


def valid_request_id(value):
    # Request IDs are used as filenames. Accept older simple IDs as well as UUIDs.
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value) is not None


def reconciled_decision(entry, request_id):
    """Recover the original decision when an allowlist commit outlived its archive write."""
    approval = entry.get("approval") or {}
    if isinstance(approval, dict) and approval.get("request_id") == request_id:
        return {
            key: approval[key] for key in (
                "decided_by", "decided_at", "decision_note", "auto_approved",
                "approved_by", "approved_at", "approved_sha256", "schema_added",
            ) if key in approval
        }
    return {"decided_by": "auto-reconcile", "decision_note": "allowlist already matches candidate"}
