# Copyright (c) 2026 vLLM Ascend contributors. Apache-2.0.
"""Rebase and git plumbing tests for the main2main PR maintenance commands."""

import subprocess
from pathlib import Path

import pytest
from main2main_flow.pr_maintenance import agent
from main2main_flow.pr_maintenance import github as gh
from main2main_flow.pr_maintenance import rebase as rb
from main2main_flow.pr_maintenance import review as rv
from main2main_flow.pr_maintenance import workspace as ws
from main2main_flow.scripts.utils.baseline_rebase import RebaseResult


def _completed(returncode: int = 0, stdout: str = "transcript\n") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr="")


@pytest.fixture()
def repo(tmp_path):
    """A git repository with one committed file."""
    path = tmp_path / "repo"
    path.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Local Test")
    git("config", "user.email", "test@example.invalid")
    (path / "feature.py").write_text("value = 1\n")
    git("add", "feature.py")
    git("commit", "-qm", "initial")
    return path


# --- Labels ---


def test_rearm_ci_removes_then_adds(monkeypatch):
    calls = []
    monkeypatch.setattr(gh, "ensure_label", lambda *args: calls.append(("ensure", args[0])))
    monkeypatch.setattr(gh, "remove_label", lambda pr, label: calls.append(("remove", label)))
    monkeypatch.setattr(gh, "add_label", lambda pr, label: calls.append(("add", label)))
    monkeypatch.setattr(gh.time, "sleep", lambda seconds: None)

    gh.rearm_ci(7)

    assert calls == [
        ("ensure", gh.CI_RUN_LABEL),
        ("remove", gh.CI_RUN_LABEL),
        ("add", gh.CI_RUN_LABEL),
    ]


# --- Workspace ---


def test_changed_paths_includes_untracked(repo):
    (repo / "new.py").write_text("x = 1\n")
    assert ws.changed_paths(repo) == ["new.py"]


def test_commit_changes_returns_new_head(repo):
    before = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    (repo / "feature.py").write_text("value = 2\n")
    after = ws.commit_changes(repo, "fix: change value")
    assert after != before
    assert ws.changed_paths(repo) == []


def test_commit_changes_signs_the_commit(repo):
    (repo / "feature.py").write_text("value = 3\n")
    ws.commit_changes(repo, "fix: change value again")
    body = subprocess.check_output(["git", "-C", str(repo), "log", "-1", "--format=%B"], text=True)
    assert "Signed-off-by:" in body


def test_push_with_lease_pins_the_checked_out_head(monkeypatch, repo):
    captured = []

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(command, **kwargs):
        captured.append(command)
        return _Result()

    monkeypatch.delenv("MAIN2MAIN_PUSH_TOKEN", raising=False)
    monkeypatch.setattr(ws.subprocess, "run", fake_run)
    ws.push_with_lease(repo, "main2main_auto", "abc123")

    command = captured[0]
    assert "--force-with-lease=refs/heads/main2main_auto:abc123" in command
    assert command[-1] == "HEAD:refs/heads/main2main_auto"


# --- Rebase guard ---


def test_rebase_pr_branch_refuses_to_replace_the_branch(monkeypatch, repo):
    before = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr(
        "main2main_flow.scripts.utils.baseline_rebase.rebase_baseline",
        lambda *args, **kwargs: RebaseResult(mode="exhausted", ok=True, use_fresh=True),
    )

    outcome = rb.rebase_pr_branch(repo, "deadbeef")

    assert outcome["ok"] is False
    assert "refusing" in outcome["detail"]
    after = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert after == before


def test_rebase_pr_branch_uses_the_strict_guarded_rebase(monkeypatch, repo):
    captured = {}

    def fake_rebase(ascend_path, **kwargs):
        captured["path"] = Path(ascend_path)
        captured.update(kwargs)
        return RebaseResult(mode="adapter", ok=True, conflict_files=["vllm_ascend/x.py"], rounds=2, resolved_pin="v1")

    monkeypatch.setattr("main2main_flow.scripts.utils.baseline_rebase.rebase_baseline", fake_rebase)

    outcome = rb.rebase_pr_branch(repo, "deadbeef")

    assert outcome["ok"] is True
    assert outcome["mode"] == "adapter"
    assert outcome["conflicts"] == ["vllm_ascend/x.py"]
    assert outcome["pin"] == "v1"
    assert captured["path"] == repo
    assert captured["upstream_sha"] == "deadbeef"
    assert captured["strict"] is True
    assert captured["allow_ai"] is True


def test_rebase_pr_branch_reports_a_failed_rebase(monkeypatch, repo):
    monkeypatch.setattr(
        "main2main_flow.scripts.utils.baseline_rebase.rebase_baseline",
        lambda *args, **kwargs: RebaseResult(mode="guard_failed", ok=False, detail="pin moved"),
    )

    outcome = rb.rebase_pr_branch(repo, "deadbeef")

    assert outcome == {"ok": False, "mode": "guard_failed", "detail": "pin moved"}


# --- Pre-rebase (the shared pre-step of the fix and resolve-review chains) ---


def test_pre_rebase_reports_a_moved_branch(monkeypatch, repo):
    monkeypatch.setattr(rb, "fetch_upstream", lambda ws: "base1234")
    monkeypatch.setattr(
        rb, "rebase_pr_branch",
        lambda ws, sha: {"ok": True, "mode": "adapter", "conflicts": ["vllm_ascend/x.py"],
                          "rounds": 1, "pin": "v1", "head": "movedhead"},
    )

    outcome = rb.pre_rebase(repo)

    assert outcome["ok"] is True
    assert outcome["base_sha"] == "base1234"
    assert outcome["moved"] is True
    assert outcome["head"] == "movedhead"
    assert outcome["conflicts"] == ["vllm_ascend/x.py"]


def test_pre_rebase_reports_an_unmoved_branch(monkeypatch, repo):
    entry = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    monkeypatch.setattr(rb, "fetch_upstream", lambda ws: "base1234")
    monkeypatch.setattr(
        rb, "rebase_pr_branch",
        lambda ws, sha: {"ok": True, "mode": "clean", "conflicts": [],
                          "rounds": 0, "head": entry},
    )

    outcome = rb.pre_rebase(repo)

    assert outcome["ok"] is True
    assert outcome["moved"] is False


def test_pre_rebase_carries_the_base_sha_through_a_failure(monkeypatch, repo):
    monkeypatch.setattr(rb, "fetch_upstream", lambda ws: "base1234")
    monkeypatch.setattr(
        rb, "rebase_pr_branch",
        lambda ws, sha: {"ok": False, "mode": "exhausted", "detail": "unresolvable"},
    )

    outcome = rb.pre_rebase(repo)

    assert outcome["ok"] is False
    assert outcome["base_sha"] == "base1234"
    # A failed rebase never claims to have moved anything.
    assert outcome["moved"] is False


def test_pre_rebase_mirrors_the_rebase_chatter_to_stderr(monkeypatch, repo, capsys):
    # Run 49248150745 (PR 25909): baseline_rebase's ts_print chatter landed
    # on stdout ahead of the fix chain's JSON document, so the workflow's
    # jq read every apply output as the empty string.  The chatter must land
    # on stderr; pr_maintenance's stdout is reserved for JSON contracts.
    def chatty(ws, sha):
        print("[00:00:00.000] [baseline-rebase] replaying baseline aaa onto bbb")
        return {"ok": True, "mode": "clean", "conflicts": [], "rounds": 0,
                "pin": "v1", "head": "chatterhead"}

    monkeypatch.setattr(rb, "fetch_upstream", lambda ws: "base1234")
    monkeypatch.setattr(rb, "rebase_pr_branch", chatty)

    outcome = rb.pre_rebase(repo)

    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[baseline-rebase]" in captured.err
    assert outcome["ok"] is True
    assert outcome["head"] == "chatterhead"


# --- Rebase flow ---


def test_rebase_publishes_the_baseline_write_back(monkeypatch, tmp_path):
    comments = []
    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(
        rb,
        "rebase_pr_branch",
        lambda workspace, sha: {
            "ok": True,
            "mode": "adapter",
            "conflicts": [],
            "rounds": 1,
            "pin": "v1",
            "head": "b" * 40,
        },
    )
    monkeypatch.setattr(rb, "lint_gate", lambda workspace: (True, "ruff 0.14.0"))
    monkeypatch.setattr(rb, "changed_paths", lambda workspace: [])
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: None)
    monkeypatch.setattr(
        rb,
        "update_baseline_if_current",
        lambda workspace: (True, "updated to `b`; the next daily run inherits this state"),
    )
    monkeypatch.setattr(rb, "rearm_ci", lambda pr: None)
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 0

    assert comments
    assert "baseline" in comments[-1]
    assert "next daily run" in comments[-1]


def test_rebase_commits_ruff_autofixes_before_the_push(monkeypatch, tmp_path):
    comments = []
    pushed = []
    committed = {}

    def fake_rebase_pr_branch(workspace, sha):
        return {"ok": True, "mode": "adapter", "conflicts": [], "rounds": 1, "pin": "v1", "head": "b" * 40}

    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(rb, "rebase_pr_branch", fake_rebase_pr_branch)
    # The gate auto-fixed in place; the leftovers become the new head.
    monkeypatch.setattr(rb, "lint_gate", lambda workspace: (True, "ruff 0.14.0 (2 files auto-fixed)"))
    monkeypatch.setattr(rb, "changed_paths", lambda workspace: ["feature.py"])

    def fake_commit(workspace, message):
        committed["message"] = message
        return "c" * 40

    monkeypatch.setattr(rb, "commit_changes", fake_commit)
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: pushed.append((ref, sha)))
    monkeypatch.setattr(rb, "update_baseline_if_current", lambda workspace: (True, "updated"))
    monkeypatch.setattr(rb, "rearm_ci", lambda pr: None)
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 0

    assert committed["message"] == "style: apply ruff auto-fixes after rebase"
    assert pushed == [("main2main_auto_1", "a" * 40)]
    # The style commit is the new head the completion comment reports.
    assert f"new head: `{'c' * 12}`" in comments[-1]


def _patch_gate_retry(monkeypatch, prompts=None, agent_error=None, blocked=None):
    """Stub the gate-retry round's agent, trace, and CI-guard dependencies.

    ``run_agent``/``write_trace`` are module-level imports in ``rebase``;
    ``snapshot_ci_config``/``drop_ci_changes`` are resolved from ``review``
    at call time (the deferred import breaks the cycle), so the stubs live
    there.  Returns a call counter for the agent round.
    """
    calls = {"agent": 0}

    def fake_agent(prompt, workspace, model=None):
        calls["agent"] += 1
        if prompts is not None:
            prompts.append(prompt)
        if agent_error is not None:
            raise agent_error
        return _completed()

    monkeypatch.setattr(rb, "run_agent", fake_agent)
    monkeypatch.setattr(rb, "write_trace", lambda output, path: None)
    monkeypatch.setattr(rv, "snapshot_ci_config", lambda workspace: {})
    monkeypatch.setattr(rv, "drop_ci_changes", lambda workspace, snapshot, phase="": list(blocked or []))
    return calls


def test_rebase_stops_when_ruff_still_fails(monkeypatch, tmp_path):
    comments = []
    pushed = []
    prompts = []

    def fake_rebase_pr_branch(workspace, sha):
        return {"ok": True, "mode": "adapter", "conflicts": [], "rounds": 1, "pin": "v1", "head": "b" * 40}

    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(rb, "rebase_pr_branch", fake_rebase_pr_branch)
    monkeypatch.setattr(rb, "lint_gate", lambda workspace: (False, "ruff 0.14.0: errors remained\nF401 feature.py:1"))
    agent_calls = _patch_gate_retry(monkeypatch, prompts=prompts)
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: pushed.append((ref, sha)))
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 1

    # One bounded retry round ran, its prompt carried the gate output ...
    assert agent_calls["agent"] == 1
    assert "F401 feature.py:1" in prompts[0]
    # ... and the failure comment names it and still quotes the errors.
    assert comments and "ruff still fails" in comments[0]
    assert "gate-retry round" in comments[0]
    assert "F401" in comments[0]
    assert pushed == []


def test_rebase_gate_retry_repairs_the_tree(monkeypatch, tmp_path):
    comments = []
    pushed = []
    prompts = []
    gate = {"calls": 0}

    def flaky_lint(workspace):
        gate["calls"] += 1
        # First verdict red (the duplicate keyword git auto-merged in), the
        # post-retry re-check green (the agent deleted one copy).
        return gate["calls"] > 1, "ruff 0.14.0: invalid-syntax: Duplicate keyword argument"

    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(
        rb,
        "rebase_pr_branch",
        lambda workspace, sha: {"ok": True, "mode": "adapter", "conflicts": [], "rounds": 1, "pin": "v1", "head": "b" * 40},
    )
    monkeypatch.setattr(rb, "lint_gate", flaky_lint)
    agent_calls = _patch_gate_retry(monkeypatch, prompts=prompts)
    monkeypatch.setattr(rb, "changed_paths", lambda workspace: [])
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: pushed.append((ref, sha)))
    monkeypatch.setattr(rb, "update_baseline_if_current", lambda workspace: (True, "updated"))
    monkeypatch.setattr(rb, "rearm_ci", lambda pr: None)
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 0

    assert gate["calls"] == 2
    assert agent_calls["agent"] == 1
    # The retry prompt names the workspace, the duplicate shape, and the gate output.
    assert str(tmp_path / "ws") in prompts[0]
    assert "ONE copy" in prompts[0]
    assert "Duplicate keyword argument" in prompts[0]
    # The repaired tree is pushed and the completion comment published.
    assert pushed == [("main2main_auto_1", "a" * 40)]
    assert "rebase completed" in comments[-1]


def test_rebase_gate_retry_can_be_disabled(monkeypatch, tmp_path):
    comments = []
    monkeypatch.setenv("MAIN2MAIN_REBASE_GATE_RETRY", "0")

    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(
        rb,
        "rebase_pr_branch",
        lambda workspace, sha: {"ok": True, "mode": "adapter", "conflicts": [], "rounds": 1, "pin": "v1", "head": "b" * 40},
    )
    monkeypatch.setattr(rb, "lint_gate", lambda workspace: (False, "ruff 0.14.0: F401 feature.py:1"))
    agent_calls = _patch_gate_retry(monkeypatch)
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: None)
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 1

    assert agent_calls["agent"] == 0
    # The single-shot wording, without the retry suffix.
    assert comments and "after the auto-fix;" in comments[0]
    assert "gate-retry" not in comments[0]


def test_rebase_gate_retry_refuses_ci_config_edits(monkeypatch, tmp_path):
    comments = []
    pushed = []

    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(
        rb,
        "rebase_pr_branch",
        lambda workspace, sha: {"ok": True, "mode": "adapter", "conflicts": [], "rounds": 1, "pin": "v1", "head": "b" * 40},
    )
    monkeypatch.setattr(rb, "lint_gate", lambda workspace: (False, "ruff 0.14.0: F401 feature.py:1"))
    agent_calls = _patch_gate_retry(monkeypatch, blocked=[".github/workflows/pr_test.yaml"])
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: pushed.append((ref, sha)))
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 1

    assert agent_calls["agent"] == 1
    assert any("CI configuration" in body for body in comments)
    assert pushed == []


def test_rebase_gate_retry_lets_the_gate_decide_after_a_launch_failure(monkeypatch, tmp_path):
    comments = []
    pushed = []

    monkeypatch.setattr(rb, "gh_json", lambda *args, **kwargs: {"head": {"ref": "main2main_auto_1"}})
    monkeypatch.setattr(rb, "is_auto_pr", lambda pull: (True, ""))
    monkeypatch.setattr(rb, "is_conflicting", lambda pull: True)
    monkeypatch.setattr(rb, "prepare_workspace", lambda workspace, payload: "a" * 40)
    monkeypatch.setattr(rb, "fetch_upstream", lambda workspace: "u" * 40)
    monkeypatch.setattr(
        rb,
        "rebase_pr_branch",
        lambda workspace, sha: {"ok": True, "mode": "adapter", "conflicts": [], "rounds": 1, "pin": "v1", "head": "b" * 40},
    )
    monkeypatch.setattr(rb, "lint_gate", lambda workspace: (False, "ruff 0.14.0: F401 feature.py:1"))
    agent_calls = _patch_gate_retry(
        monkeypatch, agent_error=subprocess.TimeoutExpired(cmd="opencode", timeout=1))
    monkeypatch.setattr(rb, "push_with_lease", lambda workspace, ref, sha: pushed.append((ref, sha)))
    monkeypatch.setattr(rb, "comment", lambda pr, body: comments.append(body))

    assert rb.rebase(7, tmp_path / "ws", force=True) == 1

    # The launch failure was absorbed; the lint re-run decided the round.
    assert agent_calls["agent"] == 1
    assert comments and "ruff still fails" in comments[0]
    assert pushed == []


# --- Gate-retry prompt ---


def test_build_rebase_retry_prompt_names_the_duplicate_rule_and_gate_output(tmp_path):
    note = 'ruff 0.14.0: invalid-syntax: Duplicate keyword argument "sliding_window_cache_dtype"'
    prompt = agent.build_rebase_retry_prompt(tmp_path, note)

    assert str(tmp_path) in prompt
    assert note in prompt
    assert "ONE copy" in prompt
    assert "NEVER keep both copies" in prompt
    assert ".github/" in prompt
