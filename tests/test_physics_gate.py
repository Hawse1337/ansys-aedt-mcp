# -*- coding: utf-8 -*-
"""Physics pre-registration gate tests (no AEDT)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aedt_guard import physics_gate


def _contract(**extra):
    data = {
        "schema_version": 1,
        "case_id": "demo",
        "band_ghz": [24.0, 32.0],
        "mechanisms": {"coax": {"type": "TEM"}},
        "predictions": {"s11": {"expected_features": []}},
        "invariants": ["|S11| <= 1"],
        "falsification_tests": ["pitch change must move the notch"],
    }
    data.update(extra)
    return data


class PhysicsGateTests(unittest.TestCase):
    def test_requirement_env_and_policy(self):
        with patch.dict("os.environ", {"AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT": "1"}):
            required, reason = physics_gate.requirement()
            self.assertTrue(required)
            self.assertIn("PHYSICS_CONTRACT", reason)
        with patch.dict("os.environ", {"AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT": "0"}):
            self.assertFalse(physics_gate.requirement()[0])

    def test_required_missing_contract_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            out.mkdir()
            with patch.dict("os.environ", {"AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT": "1"}):
                with self.assertRaises(physics_gate.PhysicsGateError):
                    physics_gate.check_for_run(out, builder_id="demo")

    def test_valid_contract_is_loaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            out.mkdir()
            path = out / physics_gate.CONTRACT_NAME
            path.write_text(json.dumps(_contract(builder_id="demo", design="D")), encoding="utf-8")
            with patch.dict("os.environ", {"AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT": "1"}):
                contract, meta = physics_gate.check_for_run(
                    out, builder_id="demo", design="D"
                )
            self.assertEqual(contract["case_id"], "demo")
            self.assertTrue(meta["required"])
            self.assertEqual(meta["sha256"], physics_gate._sha256(path))

    def test_incomplete_or_mismatched_contract_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "run"
            out.mkdir()
            path = out / physics_gate.CONTRACT_NAME
            path.write_text(json.dumps({"schema_version": 1, "case_id": "x"}), encoding="utf-8")
            with self.assertRaises(physics_gate.PhysicsGateError):
                physics_gate.check_for_run(out)
            path.write_text(json.dumps(_contract(builder_id="other")), encoding="utf-8")
            with self.assertRaises(physics_gate.PhysicsGateError):
                physics_gate.check_for_run(out, builder_id="demo")

    def test_contract_can_be_in_campaign_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "campaign" / "run"
            out.mkdir(parents=True)
            (root / "campaign" / physics_gate.CONTRACT_NAME).write_text(
                json.dumps(_contract()), encoding="utf-8"
            )
            with patch.dict("os.environ", {"AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT": "1"}):
                contract, _ = physics_gate.check_for_run(out)
            self.assertEqual(contract["case_id"], "demo")

    def test_disabled_gate_returns_none_without_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"AEDT_GUARD_REQUIRE_PHYSICS_CONTRACT": "0"}):
                contract, meta = physics_gate.check_for_run(tmp)
            self.assertIsNone(contract)
            self.assertFalse(meta["required"])


if __name__ == "__main__":
    unittest.main()
