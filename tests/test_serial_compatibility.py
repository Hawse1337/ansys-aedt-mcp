"""Offline HFSS serial policy and AEDT 2023 R1 blocking solve regressions."""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import pytest

from aedt_guard import SpecError, resolve_solver_settings
from aedt_guard.sim import FAILED, CampaignRunner
from aedt_guard.worker_adapter import GuardedAdapter
from aedt_target import AedtTarget
from pyaedt_capabilities import CapabilityError, OfficialCapabilities


# This suite emulates a four-core solve even on a small or busy CI runner.
@pytest.mark.usefixtures("idle_test_machine")
class SerialCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.app = SimpleNamespace(
            design_type="HFSS", project_name="P", design_name="D",
            get_setups=lambda: ["S1", "S2"], validate_simple=Mock(return_value=True),
            analyze_setup=Mock(return_value=True),
        )
        self.messages = Mock(return_value=[])
        self.desktop = SimpleNamespace(
            aedt_version_id="2023.1", odesktop=SimpleNamespace(GetMessages=self.messages),
        )
        self.capabilities = OfficialCapabilities(app_resolver=lambda **kw: self.app)
        self.spec = {"execution_policy": {"frequency_distribution": "serial", "num_cores": 4}}
        self.adapter = GuardedAdapter(
            pid=1, port=None, project_name="P", design_name="D", setup_name="S1",
            extra_setups=["S2"], cuts=[], worker_timeout=30,
            solver_settings=resolve_solver_settings(self.spec, cpu_count=8),
        )
        self.adapter._call = self._analyze
        self.adapter.preflight = Mock(return_value={"validation_passed": True})
        self.adapter.wait = Mock()
        self.adapter.wait_setup = Mock()
        self.adapter.finalize = Mock(return_value={"saved": True, "solution_data_complete": True})
        self.adapter.export_convergence = Mock(return_value={"evidence": {"assessment": "converged"}})
        self.adapter.export_farfield = Mock(return_value={})
        self.adapter.export_touchstone = Mock(return_value={"details": {"row_count": 3}})
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.runner = CampaignRunner(
            store=Mock(), adapter=self.adapter, spec=self.spec, run_id="run", timeout_s=1,
            artifact_dir=directory.name, evaluator=Mock(return_value={"feasible": True}),
        )

    def _analyze(self, command, arguments):
        self.assertEqual(command, "analyze_design")
        with patch("aedt_guard.audit.enforce_analyze", return_value={"allowed": True}):
            return self.capabilities._analyze_design(
                self.desktop, AedtTarget("pid", 1), arguments, {},
            )

    def test_blocking_serial_solve_skips_polling_for_both_setups(self):
        self.messages.return_value = ["Old engine terminated unexpectedly"]
        self.assertEqual(self.runner.run(), "COMPLETED", self.runner.stage_log)
        self.assertEqual(self.messages.call_args_list, [call("P", "D", 2)] * 4)
        submissions = [item.kwargs for item in self.app.analyze_setup.call_args_list]
        self.assertEqual([item["name"] for item in submissions], ["S1", "S2"])
        for item in submissions:
            self.assertTrue(item["blocking"])
            self.assertEqual((item["cores"], item["tasks"], item["gpus"]), (4, 1, None))
            self.assertFalse(item["use_auto_settings"])
            self.assertEqual(item["allowed_distribution_types"], ["Variations"])
            self.assertEqual(item["num_variations_to_distribute"], 1)
        self.adapter.wait.assert_not_called()
        self.adapter.wait_setup.assert_not_called()
        self.adapter.finalize.assert_called_once()
        self.adapter.export_convergence.assert_called_once()

    def test_blocking_return_does_not_replace_solution_evidence(self):
        self.adapter.finalize.return_value = {"saved": True, "solution_data_complete": False}
        self.assertEqual(self.runner.run(), FAILED)
        self.assertIn("E_SOLVE_NO_DATA", self.runner.stage_log[-1]["error"])
        self.assertNotIn("SOLVED", [entry["stage"] for entry in self.runner.stage_log])
        self.adapter.export_farfield.assert_not_called()

    def test_auto_serial_uses_one_admission_for_both_setups(self):
        from aedt_guard.resources import update_policy

        update_policy({"enabled": True, "cores_per_job": 6})
        self.spec["execution_policy"] = {"frequency_distribution": "serial", "max_total_cores": 5}
        queued = resolve_solver_settings(self.spec, cpu_count=8)
        self.adapter.solver_settings = queued
        self.assertEqual(self.runner.run(), "COMPLETED", self.runner.stage_log)
        self.assertIsNone(queued["total_cores"])
        self.assertEqual(self.runner.stage_log[0]["resource_allocation"]["cores"], 5)
        self.assertEqual(self.runner.stage_log[0]["solver_settings"]["total_cores"], 5)
        calls = [c.kwargs for c in self.app.analyze_setup.call_args_list]
        self.assertEqual([c["name"] for c in calls], ["S1", "S2"])
        for c in calls:
            self.assertEqual((c["cores"], c["tasks"], c["gpus"]), (5, 1, None))
            self.assertEqual(c["allowed_distribution_types"], ["Variations"])
            self.assertFalse(c["use_auto_settings"])

    def test_repeated_engine_error_is_new_even_if_text_matches_old_message(self):
        error = "HFSS Engine terminated unexpectedly"
        self.messages.side_effect = [[error], [error, error]]
        self.assertEqual(self.runner.run(), FAILED)
        self.assertIn("E_SOLVE_ENGINE_EXIT", self.runner.stage_log[-1]["error"])
        self.assertEqual(self.runner.stage_log[-1]["native_errors"], [error])
        self.app.analyze_setup.assert_called_once()
        self.adapter.finalize.assert_not_called()

    def test_extra_setup_engine_exit_stops_before_export(self):
        self.messages.side_effect = [[], [], [], ["ENGINE TERMINATED UNEXPECTEDLY"]]
        self.assertEqual(self.runner.run(), FAILED)
        self.assertIn("E_SOLVE_ENGINE_EXIT", self.runner.stage_log[-1]["error"])
        self.adapter.finalize.assert_not_called()

    def test_modern_aedt_remains_asynchronous(self):
        self.desktop.aedt_version_id = "2026.1"
        receipt = self.adapter.submit()
        self.assertFalse(receipt["native_blocking"])
        self.assertFalse(self.app.analyze_setup.call_args.kwargs["blocking"])
        self.messages.assert_not_called()

    def test_serial_rejects_multiple_tasks_in_spec_and_direct_submission(self):
        self.spec["execution_policy"]["num_tasks"] = 2
        with self.assertRaisesRegex(SpecError, "one solver task"):
            resolve_solver_settings(self.spec, cpu_count=8)
        with self.assertRaisesRegex(CapabilityError, "one task"):
            self._analyze("analyze_design", {
                "project_name": "P", "design_name": "D", "setup_name": "S1",
                "frequency_distribution": "serial", "num_cores": 4, "num_tasks": 2,
            })
        self.app.analyze_setup.assert_not_called()
