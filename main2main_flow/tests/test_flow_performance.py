# SPDX-License-Identifier: Apache-2.0
import threading
from types import SimpleNamespace

import pytest

from main2main_flow import flow
from main2main_flow.scripts.utils.gate_test_edits import check_ut_edits, snapshot_ut


@pytest.mark.parametrize("parallel", [True, False])
def test_baseline_uses_pinned_checkout_and_joins(monkeypatch, tmp_path, parallel):
    f = flow.Main2MainFlow(vllm_path=str(tmp_path), vllm_ascend_path=str(tmp_path))
    monkeypatch.setenv("MAIN2MAIN_PARALLEL_BASELINE", str(int(parallel)))
    monkeypatch.setattr(flow, "WORKSPACE_DIR", tmp_path)
    monkeypatch.setattr(flow, "detect", lambda *a: ({"base_commit": "aaa", "target_commit": "bbb"}, True))
    monkeypatch.setattr(flow, "run_plan", lambda *a, **k: {
        "steps": [{"id": "s1", "upstream_patch": "", "changed_files": ""}], "total_commits": 1})
    monkeypatch.setattr(flow, "reset_base_snapshots", lambda: None)
    monkeypatch.setattr(flow, "emit_plan_summary", lambda *a: None)
    events = []
    started, scanned = threading.Event(), threading.Event()

    def baseline(*args):
        events.append("baseline")
        started.set()
        if scanned.wait(5):
            events.append("done")

    def scan(*args):
        if parallel:
            assert started.wait(5)
        events.append("scan")
        scanned.set()

    monkeypatch.setattr(flow, "run_git", lambda *a: events.append(a[1:]))
    monkeypatch.setattr(flow, "compute_base_ut_baseline", baseline)
    monkeypatch.setattr(f, "_scan_interface_report", scan)
    monkeypatch.setattr(flow, "compute_base_broken_imports", lambda *a: events.append("imports"))
    monkeypatch.setattr(flow, "compute_base_mypy_issues", lambda *a: events.append("mypy"))
    assert f.analyze_commit_and_plan_step() == flow.HasCommit
    prefix = [("checkout", "aaa"), "baseline", "scan"] if parallel else ["scan", ("checkout", "aaa"), "baseline"]
    assert events == [*prefix, "done", "imports", "mypy"]


@pytest.mark.parametrize("edit", ["assertion", "expected", "delete", "comment"])
def test_mypy_only_protects_ut_expectations(tmp_path, edit):
    path = tmp_path / "tests/ut/test_pool_worker.py"
    path.parent.mkdir(parents=True)
    original = b"expected_gvas = [100, 200]\nnp.testing.assert_array_equal(second, [100])\n"
    path.write_bytes(original)
    before = snapshot_ut(tmp_path)
    if edit == "delete":
        path.unlink()
    elif edit == "comment":
        path.write_bytes(original.rstrip() + b"  # type: ignore[arg-type]\n")
    elif edit == "expected":
        path.write_bytes(original.replace(b"200", b"201"))
    else:
        path.write_bytes(original.replace(b"second, [100]", b"second, expected_gvas"))
    check_ut_edits(tmp_path, before, {"checks": ["mypy"]})
    if edit == "comment":
        assert b"type: ignore" in path.read_bytes()
    else:
        assert path.read_bytes() == original


def test_qa_reuses_only_same_positive_review(monkeypatch, tmp_path):
    f = flow.Main2MainFlow()
    calls = []
    patch = SimpleNamespace(stdout=b"diff" * 3000, returncode=0)
    monkeypatch.setattr(flow.subprocess, "run", lambda *a, **kw: patch)
    monkeypatch.setattr(flow, "run_git", lambda path, cmd, *args: "abc" if cmd == "rev-parse" else "")
    monkeypatch.setattr(flow, "run_git_bytes", lambda *a: patch.stdout)
    monkeypatch.setattr(f, "_interface_assessment", lambda *a, **kw: (None, None))
    review = tmp_path / "review.json"

    def critic(*a, **kw):
        calls.append(1)
        review.write_text('{"verdict":"pass","issues":[]}')
        return "reviewed", "sid"

    def run():
        assert f._run_adapter_qa("asc", "up", "s1", str(tmp_path), "", qa_session_id="sid") == ([], [], "sid")

    monkeypatch.setattr(flow, "run_opencode_review", critic)
    run()
    run()
    assert len(calls) == 1
    patch.stdout += b"beyond prompt excerpt"
    run()
    (tmp_path / flow.EACH_STEP_SUMMARY_FILE).write_text("changed")
    run()
    review.write_text("{}")
    run()
    monkeypatch.setenv("MAIN2MAIN_REUSE_QA", "0")
    run()
    assert len(calls) == 5


@pytest.mark.parametrize("other", [[], ["other.py"]])
def test_deferred_step_preserves_gate_obligation(monkeypatch, other):
    f = flow.Main2MainFlow()
    f.state.steps = [{"id": "step-2"}]
    f.state.changed_files = ["vllm_ascend/engine.py"]
    f.state.step_e2e_tolerated = {"step-1": ["a.py::test_a"]}
    f._e2e_history = SimpleNamespace(pending_at_gate=lambda *a: {"a.py::test_a"})
    monkeypatch.setattr(flow, "_resolve_test_cases", lambda: ["a.py::test_a", *other])
    calls = []
    monkeypatch.setattr(f, "_run_e2e_cases", lambda step, cases: calls.append(cases))
    monkeypatch.setattr(f, "_finish_e2e_round", lambda *a: True)
    assert f._run_e2e_test()
    assert calls == ([other] if other else [])
    assert f.state.step_e2e_reused == {"step-2": ["a.py::test_a"]}
    assert f._gate_step_cases(full=False) == (["a.py::test_a"], {"a.py::test_a"})
    f.state.retry_count = 1
    f._e2e_retry_cases = ["a.py::test_a"]
    assert f._run_e2e_test()
    assert calls[-2:] == [["a.py::test_a"], ["a.py::test_a", *other]]
