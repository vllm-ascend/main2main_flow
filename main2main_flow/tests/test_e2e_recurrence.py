# SPDX-License-Identifier: Apache-2.0
"""Isolate base probes and require concrete evidence before saving an AI round."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from packaging.version import Version

from main2main_flow.scripts.utils import e2e_recurrence as recurrence
from main2main_flow.scripts.utils import run_tests as rt


FILE = "tests/e2e/one_card/test_demo.py"
CASE = FILE + "::test_decode[param]"
FRAME = "vllm_ascend/ops/dispatch.py"
UPSTREAM = "vllm/engine.py"


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def failure(tmp_path, code="107020", case=CASE):
    log = tmp_path / "worker.log"
    write(log, 'File "/tmp/vllm/engine.py", line 44, in profile_run\n'
               'File "/tmp/vllm_ascend/ops/dispatch.py", line 88, in dispatch\n'
               f'PID: 182 RuntimeError: synchronize failed, error code is {code}\n')
    summary = tmp_path / "summary.json"
    write(summary, json.dumps({"failed_test_cases": [case], "code_bugs": [
        {"failed_test_cases": [case], "error_type": "RuntimeError",
         "error_message": "Engine core initialization failed."}]}))
    return {"tests": [case], "ci_result": "failed", "can_commit": False,
            "suite_results": {case: {"test": case, "ci_result": "failed",
                                     "run_suite_exit_code": 1, "log_path": str(log),
                                     "summary_path": str(summary)}}}


@pytest.fixture
def history(tmp_path, monkeypatch):
    for key in ("MAIN2MAIN_E2E_BASELINE", "MAIN2MAIN_RUN_TESTS_REMOTE"):
        monkeypatch.delenv(key, raising=False)
    write(tmp_path / "asc" / FILE, "def test_decode(): pass\n")
    write(tmp_path / "asc" / FRAME, "original\n")
    write(tmp_path / "up" / UPSTREAM, "upstream\n")
    return recurrence.E2EHistory(tmp_path / "asc", tmp_path / "up", "", "", tmp_path)


def test_pending_rechecks_sources_and_requires_exact_selector(history, tmp_path, monkeypatch):
    history.observe("s1", 0, failure(tmp_path), 1, {})
    assert not history.pending_at_gate([CASE], 1)
    history.deferred.update(history.previous)
    assert history.pending_at_gate([FILE, CASE], 1) == {CASE}
    assert not history.pending_at_gate([CASE], 0)
    for path in (history.ascend / FRAME, history.ascend / FILE, history.vllm / UPSTREAM):
        old = path.read_bytes()
        path.write_bytes(b"modified")
        assert not history.pending_at_gate([CASE], 1)
        path.write_bytes(old)
    monkeypatch.setenv("MAIN2MAIN_REUSE_DEFERRED_E2E", "0")
    assert not history.pending_at_gate([CASE], 1)
    monkeypatch.delenv("MAIN2MAIN_REUSE_DEFERRED_E2E")
    (tmp_path / "worker.log").unlink()
    assert not history.pending_at_gate([CASE], 1)


def test_repeat_and_deferred_require_same_sources_and_error(history, tmp_path):
    result = failure(tmp_path)
    assert not history.observe("s1", 0, result, 1, {})
    write(history.ascend / "unrelated.py", "other")
    assert "unchanged" in history.observe("s1", 1, result, 1, {})
    history.deferred.update(history.previous)
    assert "deferred" in history.observe("s2", 0, result, 1, {})
    assert not history.observe("s3", 0, failure(tmp_path, "507014"), 1, {})
    assert not history.observe("s4", 0, failure(tmp_path, case=FILE + "::test_other"), 1, {})
    for path in (history.ascend / FRAME, history.ascend / FILE, history.vllm / UPSTREAM):
        old = path.read_bytes()
        path.write_bytes(b"modified")
        assert not history.observe("s5", 0, failure(tmp_path), 1, {})
        path.write_bytes(old)
    passed = {"ci_result": "passed", "suite_results": {CASE: {"ci_result": "passed"}}}
    assert not history.observe("s6", 0, passed, 1, {})
    assert not history.observe("s7", 0, failure(tmp_path), 1, {})


@pytest.mark.parametrize("fault", ["summary", "missing", "log", "generic", "exit", "mixed",
                                   "remote", "disabled", "over_limit", "invalid_node"])
def test_no_shortcut_for_ambiguous_or_unsafe_results(history, tmp_path, monkeypatch, fault):
    result = failure(tmp_path)
    row = result["suite_results"][CASE]
    limit = 1
    if fault == "summary":
        write(Path(row["summary_path"]), "invalid")
    if fault == "missing":
        result["tests"].append("lost")
    if fault == "log":
        row["log_path"] = ""
    if fault == "generic":
        result = failure(tmp_path, "")
    if fault == "exit":
        row["run_suite_exit_code"] = 2
    if fault == "mixed":
        result["suite_results"]["bad"] = {"ci_result": "harness_error"}
        limit = 2
    if fault == "remote":
        monkeypatch.setenv("MAIN2MAIN_RUN_TESTS_REMOTE", "env")
    if fault == "disabled":
        limit = 0
    if fault == "over_limit":
        result["suite_results"]["other"] = dict(row, test="other")
    if fault == "invalid_node":
        failure(tmp_path, case="other.py::test_fault")
    history.ascend_ref, history.vllm_ref = "asc", "up"
    monkeypatch.setattr(history, "_probe", lambda *args: pytest.fail("unexpected probe"))
    for attempt in range(2):
        assert not history.observe("s", attempt, result, limit, {})


def commit_pair(history):
    for repo in (history.ascend, history.vllm):
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        recurrence.run_git(repo, "add", ".")
        recurrence.run_git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.com",
                           "-c", "commit.gpgsign=false", "commit", "-qm", "base")
    history.ascend_ref = recurrence.run_git(history.ascend, "rev-parse", "HEAD").strip()
    history.vllm_ref = recurrence.run_git(history.vllm, "rev-parse", "HEAD").strip()


@pytest.mark.parametrize("mode", ["same", "changed", "missing", "error", "disabled"])
def test_detached_probe_once_preserves_live_checkouts(history, tmp_path, monkeypatch, mode):
    commit_pair(history)
    write(history.ascend / "local.py", "preserve")
    if mode == "disabled":
        monkeypatch.setenv("MAIN2MAIN_E2E_BASELINE", "0")
    calls = []

    def run(**kw):
        calls.append(kw)
        assert kw["test_cases"] == [CASE] and kw["skip_setup"] and kw["use_vllm_source"]
        assert kw["ascend_path"] != history.ascend and kw["vllm_path"] != history.vllm
        assert not (kw["ascend_path"] / "local.py").exists()
        if mode == "error":
            raise RuntimeError("no devices")
        if mode == "missing":
            return {"ci_result": "failed", "suite_results": {}}
        return failure(tmp_path / "probe", "507014" if mode == "changed" else "107020")

    monkeypatch.setattr(recurrence, "run_tests", run)
    result = failure(tmp_path)
    for step in ["s1", "s2"]:
        assert bool(history.observe(step, 0, result, 1, {})) == (mode == "same")
    assert len(calls) == (0 if mode == "disabled" else 1)
    assert history.matches_baseline(result["suite_results"], [CASE]) == (mode == "same")
    assert not history.matches_baseline(failure(tmp_path, "555")["suite_results"], [CASE])
    assert (history.ascend / "local.py").read_text() == "preserve"
    for repo in (history.ascend, history.vllm):
        assert recurrence.run_git(repo, "worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("override", [None, "dev"])
def test_baseline_probe_version_falls_back_without_generated_file(history, monkeypatch, override):
    commit_pair(history)
    monkeypatch.delenv("VLLM_VERSION", raising=False)
    env = {} if override is None else {"VLLM_VERSION": override}
    rt._set_baseline_vllm_version(history.vllm, env)
    assert env["VLLM_VERSION"] == "0.0.0.dev0"
    assert Version(env["VLLM_VERSION"]).is_devrelease
    assert Version(env["VLLM_VERSION"]) != Version("0.28.0")
    assert "VLLM_VERSION" not in os.environ


def test_baseline_probe_version_uses_stable_exact_tag_and_preserves_override(history):
    commit_pair(history)
    recurrence.run_git(history.vllm, "tag", "v1.2.3rc1")
    env = {}
    rt._set_baseline_vllm_version(history.vllm, env)
    assert env["VLLM_VERSION"] == "0.0.0.dev0"

    recurrence.run_git(history.vllm, "tag", "v1.2.3")
    env = {}
    rt._set_baseline_vllm_version(history.vllm, env)
    assert env["VLLM_VERSION"] == "1.2.3"

    env["VLLM_VERSION"] = "2.0.0rc1+local"
    rt._set_baseline_vllm_version(history.vllm, env)
    assert env["VLLM_VERSION"] == "2.0.0rc1+local"


def test_baseline_probe_version_leaves_generated_version_untouched(history, monkeypatch):
    write(history.vllm / "vllm/_version.py", "__version__ = '1.2.3'\n")
    monkeypatch.setattr(rt.subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected git call"))
    env = {"VLLM_VERSION": "dev"}
    rt._set_baseline_vllm_version(history.vllm, env)
    assert env == {"VLLM_VERSION": "dev"}


def test_probe_runs_real_pytest_on_both_original_trees(history, tmp_path, monkeypatch):
    monkeypatch.setenv("ASCEND_RT_VISIBLE_DEVICES", "0")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("MAIN2MAIN_PAIR_ALIGNED_DEVICES", raising=False)
    monkeypatch.delenv("VLLM_VERSION", raising=False)
    write(history.vllm / "vllm/__init__.py", '''try:
    from ._version import __version__
except ImportError:
    __version__ = "dev"
version = "original"
''')
    write(history.ascend / "vllm_ascend/__init__.py", '''import os
from packaging.version import Version
import vllm
version = "original"

def vllm_version_is(target):
    return Version(os.environ.get("VLLM_VERSION", vllm.__version__)) == Version(target)
''')
    write(history.ascend / FILE, '''
import os
import pytest
import vllm, vllm_ascend

@pytest.mark.parametrize("name", ["param"])
def test_decode(name):
    assert (vllm.version, vllm_ascend.version) == ("original", "original")
    assert vllm.__version__ == "dev"
    assert os.environ["VLLM_VERSION"] == "0.0.0.dev0"
    assert not vllm_ascend.vllm_version_is("0.28.0")
    print('File "/tmp/vllm_ascend/ops/dispatch.py", line 88, in dispatch')
    raise ValueError("synthetic failure")
''')
    commit_pair(history)
    for path in (history.vllm / "vllm/__init__.py", history.ascend / "vllm_ascend/__init__.py"):
        write(path, "version = 'candidate'")
    evidence = history._probe([CASE], {})
    assert set(evidence) == {CASE}
    report = next((tmp_path / "base_e2e/tests").glob("*-summary.json"))
    assert json.loads(report.read_bytes())["code_bugs"][0]["error_type"] == "ValueError"
    assert "VLLM_VERSION" not in os.environ
    assert not (history.vllm / "vllm/_version.py").exists()
