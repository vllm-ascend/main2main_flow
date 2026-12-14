# SPDX-License-Identifier: Apache-2.0
"""Exercise the mechanical-risk interface gate (MAIN2MAIN_INTERFACE_GATE=enforce).

The legacy HandoffTests assert a two-tuple _run_adapter_qa return shape while
upstream/main's method returns three values (runtime_issues, style_issues,
session) — those tests are upstream-inconsistent and unrelated to this gate.
These tests target the enforce logic directly so the gate is verifiable
without depending on that drift.
"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

with patch("shutil.which", return_value="opencode"):
    from main2main_flow.flow import Main2MainFlow

from main2main_flow.interface_report.handoff import (
    interface_risk_violations, load_report,
)


class InterfaceEnforceGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.step_dir = self.root / "steps/s1"
        self.step_dir.mkdir(parents=True)
        self.path = self.root / "qa-review.md"
        self.path.write_text("# Evidence\n## abcdef0123456789 — candidate\n", encoding="utf-8")
        self.report = load_report(str(self.path))
        self.root_id = self.report.roots[0]
        self.assessment = dict(
            report_sha256=self.report.sha256, step_id="s1",
            start_commit="a" * 40, end_commit="b" * 40,
            items=[dict(root_cause_id=self.root_id, decision="no_change",
                        reason="keyword callers",
                        evidence=["vllm/api.py:1", "vllm_ascend/caller.py:3"])],
        )

    def _write_risk_json(self, root):
        json_dir = self.path.parent / "report"
        json_dir.mkdir(parents=True, exist_ok=True)
        (json_dir / "main2main-range-report.json").write_text(
            json.dumps({
                "findings": [{
                    "root_cause_id": root,
                    "status": "risk",
                    "upstream": {"new": {"name": "get_computed_blocks"}},
                    "downstream": {"file": "vllm_ascend/core/recompute_scheduler.py", "line": 364},
                }]
            }, ensure_ascii=False) + "\n", encoding="utf-8")

    def test_load_report_reads_roots_risk_from_json(self):
        self.assertEqual(self.report.roots_risk, {})
        self._write_risk_json(self.root_id)
        report = load_report(str(self.path))
        self.assertIn(self.root_id, report.roots_risk)
        self.assertEqual(len(report.roots_risk[self.root_id]), 1)

    def test_no_change_on_risk_root_is_a_violation(self):
        self._write_risk_json(self.root_id)
        report = load_report(str(self.path))
        violations = interface_risk_violations(report, self.assessment)
        self.assertEqual(len(violations), 1)
        self.assertIn("no_change", violations[0])
        self.assertIn("risk", violations[0])

    def test_adapted_deferred_insufficient_evidence_are_not_violations(self):
        self._write_risk_json(self.root_id)
        report = load_report(str(self.path))
        for decision in ("adapted", "deferred", "insufficient_evidence"):
            data = json.loads(json.dumps(self.assessment))
            data["items"][0]["decision"] = decision
            self.assertEqual(
                interface_risk_violations(report, data), [],
                f"{decision} must not violate the risk gate")

    def test_missing_json_or_missing_assessment_yields_no_violations(self):
        self.assertEqual(interface_risk_violations(self.report, self.assessment), [])
        self.assertEqual(interface_risk_violations(self.report, None), [])
        self.assertEqual(interface_risk_violations(None, self.assessment), [])

    def test_flow_qa_pass_is_blocked_by_risk_gate_in_enforce_mode(self):
        self._write_risk_json(self.root_id)
        step = dict(id="s1", start_commit="a" * 40, end_commit="b" * 40, upstream_patch="diff")
        (self.step_dir / "step_summary.md").write_text(
            "- s1: No-op\n```interface-assessment\n"
            + json.dumps(self.assessment) + "\n```\n", encoding="utf-8")
        review = dict(
            verdict="pass", issues=[],
            interface_report_sha256=self.report.sha256, interface_step_id="s1",
            interface_report_usage=[dict(root_cause_id=self.root_id, judgment="agree",
                                         assessment="checked", evidence=["vllm_ascend/caller.py:3"])],
        )
        flow = Main2MainFlow()
        flow.state.steps = [step]
        flow.state.total_steps = 1
        flow.state.interface_report = str(self.path)
        flow.state.vllm_path = flow.state.vllm_ascend_path = str(self.root)
        args = dict(ascend_path=str(self.root), vllm_path=str(self.root), step_id="s1",
                    step_dir=str(self.step_dir), release_tag="0.1.0")

        def model(prompt, **kwargs):
            (self.step_dir / "review.json").write_text(json.dumps(review), encoding="utf-8")
            return "saved", "independent-qa"

        with (
            patch("main2main_flow.flow.subprocess.run",
                  return_value=__import__("subprocess").CompletedProcess([], 0, stdout=b"", stderr=b"")),
            patch("main2main_flow.flow.run_opencode_review", side_effect=model) as model_mock,
            patch.dict(os.environ, {"MAIN2MAIN_INTERFACE_GATE": "enforce"}),
        ):
            runtime_issues, style_issues, _ = flow._run_adapter_qa(**args)
        self.assertTrue(any("no_change" in i and "risk" in i for i in runtime_issues))
        self.assertEqual(style_issues, [])
        model_mock.assert_called_once()
        # The same tree must pass in shadow mode.
        with (
            patch("main2main_flow.flow.subprocess.run",
                  return_value=__import__("subprocess").CompletedProcess([], 0, stdout=b"", stderr=b"")),
            patch("main2main_flow.flow.run_opencode_review", side_effect=model),
        ):
            runtime, style, _ = flow._run_adapter_qa(**args)
        self.assertEqual(runtime, [])
        self.assertEqual(style, [])


if __name__ == "__main__":
    unittest.main()
