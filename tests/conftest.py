"""Redirect guard state into a temporary directory for every test run."""
from __future__ import annotations

import os
import tempfile

import pytest


@pytest.fixture(autouse=True)
def isolate_resource_ledger(monkeypatch, tmp_path):
    monkeypatch.setenv("AEDT_RESOURCE_DIR", str(tmp_path / "scheduler"))


@pytest.fixture
def idle_test_machine(monkeypatch):
    """Fake-worker routing tests must not depend on the current server load."""
    monkeypatch.setattr("aedt_guard.resources._sample", lambda: {
        "physical_cores": 32, "logical_cores": 64, "cpu_percent": 5,
        "total_memory_gb": 128, "available_memory_gb": 96,
    })


def pytest_configure(config):
    root = tempfile.mkdtemp(prefix="ansys-aedt-mcp-tests-")
    os.environ["AEDT_MCP_STATE_DIR"] = os.path.join(root, "state")
    os.environ["AEDT_CAMPAIGN_ROOT"] = os.path.join(root, "campaign")
    os.environ.setdefault("AEDT_GUARD_NO_DAEMON", "1")
    os.environ["AEDT_MCP_TEST_ALLOW_ANY_INSTALL_DIR"] = "1"
