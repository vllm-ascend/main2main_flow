# Copyright (c) 2026 vLLM Ascend contributors. Apache-2.0.
"""Review-resolution tests for the main2main PR maintenance commands."""

import subprocess
from pathlib import Path

import pytest
from main2main_flow.pr_maintenance import agent
from main2main_flow.pr_maintenance import policy
from main2main_flow.pr_maintenance import review


def pull(**changes):
    payload = {
        "state": "open",
        "labels": [{"name": "main2main"}],
        "user": {"login": "submitter-dev"},
        "head": {"repo": {"full_name": "submitter-dev/vllm-ascend"}, "ref": "main2main_auto", "sha": "abc"},
        "draft": True,
        "mergeable": False,
        "mergeable_state": "dirty",
    }
    return payload | changes


def finding(i, status="open"):
    return {"id": i, "status": status, "path": "feature.py", "line": 1, "body": "problem"}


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


@pytest.fixture(autouse=True)
def _clean_pre_rebase(monkeypatch):
    """Default every resolve-review test to a clean, unmoved pre-rebase.

    The real pre-rebase is network git; the tests that care about it replace
    this stub with their own ``monkeypatch.setattr`` (a test's own patch is
    applied later and wins).
    """
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: {"ok": True, "mode": "clean", "moved": False,
                    "base_sha": "f" * 40, "conflicts": [], "rounds": 0,
                    "head": "n" * 40},
    )


# --- Prompt ---


def test_build_prompt_mentions_every_item():
    prompt = agent.build_prompt([finding("F001")], [{"thread_id": "PRRT_1", "comments": []}])
    assert "F001" in prompt
    assert "PRRT_1" in prompt
    assert "resolution.json" in prompt


def test_build_prompt_requires_exact_ids_and_complete_items():
    prompt = agent.build_prompt([finding("F001")], [{"thread_id": "PRRT_abc", "comments": []}])
    assert 'exact "thread_id" value' in prompt
    assert "do not omit items while the" in prompt
    assert "summary must not claim an item was addressed unless its item is fixed" in prompt


def test_build_prompt_names_the_workspace_and_forbids_commits(tmp_path):
    prompt = agent.build_prompt([finding("F001")], [], workspace=tmp_path)
    assert str(tmp_path) in prompt
    assert "Do not run git commit or git push" in prompt
    assert f"git -C {tmp_path} status --porcelain" in prompt


def test_build_prompt_stays_usable_without_a_workspace():
    prompt = agent.build_prompt([finding("F001")], [])
    assert "F001" in prompt
    assert "Do not run git commit or git push" in prompt


# --- Agent invocation ---


class _Completed:
    returncode = 0
    stdout = ""
    stderr = ""


def test_run_agent_passes_a_small_prompt_on_the_command_line(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return _Completed()

    monkeypatch.setattr(agent.subprocess, "run", fake_run)
    monkeypatch.setattr(agent, "detect_auto_flag", lambda: "--auto")

    agent.run_agent("fix it", Path("/tmp/ws"))

    assert captured["command"][:7] == ["opencode", "run", "--format", "json", "--model", agent.DEFAULT_MODEL, "--auto"]
    assert captured["command"][-2:] == ["--", "fix it"]
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert "input" not in captured["kwargs"]


def test_run_agent_pipes_an_oversized_prompt_to_stdin(monkeypatch):
    captured = {}

    def fake_run(command, **kwargs):
        captured["command"] = command
        captured["kwargs"] = kwargs
        return _Completed()

    monkeypatch.setattr(agent.subprocess, "run", fake_run)
    monkeypatch.setattr(agent, "detect_auto_flag", lambda: "--auto")

    prompt = "x" * (agent.LARGE_PROMPT_CHARS + 1)
    agent.run_agent(prompt, Path("/tmp/ws"))

    assert captured["kwargs"]["input"] == prompt
    assert "stdin" not in captured["kwargs"]
    assert "--" not in captured["command"]


# --- CI guard ---


def test_drop_ci_changes_reverts_workflow_edits_but_keeps_code(repo):
    snapshot = review.snapshot_ci_config(repo)

    (repo / ".github" / "workflows").mkdir(parents=True)
    (repo / ".github" / "workflows" / "pr_test.yaml").write_text("on: push\n")
    (repo / "feature.py").write_text("value = 2\n")

    blocked = review.drop_ci_changes(repo, snapshot)

    assert blocked == [".github/workflows/pr_test.yaml"]
    assert not (repo / ".github" / "workflows" / "pr_test.yaml").exists()
    assert review.changed_paths(repo) == ["feature.py"]


def test_drop_ci_changes_leaves_code_edits_alone(repo):
    snapshot = review.snapshot_ci_config(repo)
    (repo / "feature.py").write_text("value = 2\n")

    assert review.drop_ci_changes(repo, snapshot) == []
    assert review.changed_paths(repo) == ["feature.py"]


# --- Review publication ---


def test_publish_review_outcome_replies_and_resolves(monkeypatch):
    calls = []
    monkeypatch.setattr(review, "reply_to_comment", lambda pr, cid, body: calls.append(("reply", cid)))
    monkeypatch.setattr(review, "resolve_thread", lambda tid: calls.append(("resolve", tid)))
    monkeypatch.setattr(review, "comment", lambda pr, body: calls.append(("comment", body)))
    monkeypatch.setattr(review, "add_label", lambda pr, label: calls.append(("label", label)))
    monkeypatch.setattr(review, "ai_review_enabled", lambda pr: True)

    findings = [{"id": "F001", "comment_id": 11}]
    threads = [{"thread_id": "PRRT_1", "comments": [{"id": 12, "author": "alice", "body": "x"}]}]
    resolution = {
        "items": [
            {"id": "F001", "status": "fixed", "note": "done"},
            {"id": "PRRT_1", "status": "fixed", "note": "done"},
        ],
        "summary": "fixed everything",
    }
    review.publish_review_outcome(1, findings, threads, resolution, "deadbeef", "alice")

    assert ("reply", 11) in calls
    assert ("reply", 12) in calls
    assert ("resolve", "PRRT_1") in calls
    assert any(kind == "comment" and body.startswith("/review") for kind, body in calls)


def test_publish_review_outcome_adds_the_label_when_disabled(monkeypatch):
    calls = []
    monkeypatch.setattr(review, "reply_to_comment", lambda pr, cid, body: None)
    monkeypatch.setattr(review, "resolve_thread", lambda tid: None)
    monkeypatch.setattr(review, "comment", lambda pr, body: calls.append(("comment", body)))
    monkeypatch.setattr(review, "add_label", lambda pr, label: calls.append(("label", label)))
    monkeypatch.setattr(review, "ai_review_enabled", lambda pr: False)

    review.publish_review_outcome(1, [{"id": "F001"}], [], {"items": [], "summary": "fixed"}, "deadbeef", "alice")

    assert ("label", policy.AI_REVIEW_LABEL) in calls
    assert any(kind == "comment" and body.startswith("/review") for kind, body in calls)


def test_publish_review_outcome_matches_thread_by_comment_id(monkeypatch):
    calls = []
    monkeypatch.setattr(review, "reply_to_comment", lambda pr, cid, body: calls.append(("reply", cid, body)))
    monkeypatch.setattr(review, "resolve_thread", lambda tid: calls.append(("resolve", tid)))
    monkeypatch.setattr(review, "comment", lambda pr, body: calls.append(("comment", body)))
    monkeypatch.setattr(review, "add_label", lambda pr, label: calls.append(("label", label)))
    monkeypatch.setattr(review, "ai_review_enabled", lambda pr: True)

    threads = [{"thread_id": "PRRT_1", "comments": [{"id": 12, "author": "alice", "body": "x"}]}]
    resolution = {
        "items": [{"id": "12", "status": "Fixed", "note": "done"}],
        "summary": "fixed it",
    }
    review.publish_review_outcome(1, [], threads, resolution, "deadbeef", "alice")

    assert ("reply", 12, "[Bot]: fixed in `deadbeef`. done") in calls
    assert ("resolve", "PRRT_1") in calls
    bodies = [entry[1] for entry in calls if entry[0] == "comment"]
    assert bodies and "warning" not in bodies[0]


def test_publish_review_outcome_warns_when_items_match_nothing(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(review, "reply_to_comment", lambda pr, cid, body: calls.append(("reply", cid, body)))
    monkeypatch.setattr(review, "resolve_thread", lambda tid: calls.append(("resolve", tid)))
    monkeypatch.setattr(review, "comment", lambda pr, body: calls.append(("comment", body)))
    monkeypatch.setattr(review, "add_label", lambda pr, label: None)
    monkeypatch.setattr(review, "ai_review_enabled", lambda pr: True)

    threads = [{"thread_id": "PRRT_1", "comments": [{"id": 12, "author": "alice", "body": "x"}]}]
    resolution = {
        "items": [{"id": "thread-1", "status": "fixed", "note": "done"}],
        "summary": "Addressed all four human review threads",
    }
    review.publish_review_outcome(1, [], threads, resolution, "deadbeef", "alice")

    assert ("reply", 12, "[Bot]: needs-discussion in `deadbeef`.") in calls
    assert not any(entry == "resolve" for entry in calls)
    body = [entry[1] for entry in calls if entry[0] == "comment"][0]
    assert body.startswith("/review")
    assert "warning" in body and "did not match" in body
    assert "matched none of the requested ids" in capsys.readouterr().err


def test_publish_review_outcome_warns_when_items_are_missing(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(review, "reply_to_comment", lambda pr, cid, body: calls.append(("reply", cid, body)))
    monkeypatch.setattr(review, "resolve_thread", lambda tid: calls.append(("resolve", tid)))
    monkeypatch.setattr(review, "comment", lambda pr, body: calls.append(("comment", body)))
    monkeypatch.setattr(review, "add_label", lambda pr, label: None)
    monkeypatch.setattr(review, "ai_review_enabled", lambda pr: True)

    threads = [{"thread_id": "PRRT_1", "comments": [{"id": 12, "author": "alice", "body": "x"}]}]
    review.publish_review_outcome(1, [], threads, {"summary": "did it"}, "deadbeef", "alice")

    assert not any(entry[0] == "reply" for entry in calls)
    body = [entry[1] for entry in calls if entry[0] == "comment"][0]
    assert "warning" in body
    assert "wrote no per-item resolution items" in capsys.readouterr().err


# --- resolve_review orchestration ---


class _AgentResult:
    returncode = 0
    stdout = ""
    stderr = ""


def test_resolve_review_refuses_a_personal_pr(monkeypatch):
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull(user={"login": "alice"}))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))

    assert review.resolve_review(7, Path("/tmp/ws"), (), "alice") == 1
    assert comments and "refused" in comments[0]


def test_resolve_review_pushes_then_publishes_without_restarting_ci(monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(
        review, "update_baseline_if_current", lambda ws: order.append("baseline") or (False, "not updated")
    )
    monkeypatch.setattr(review, "publish_review_outcome", lambda *args: order.append("publish"))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    # CI is requested by the patrol only after the re-review has no findings.
    assert order == ["push", "baseline", "publish"]


def test_resolve_review_does_not_post_a_separate_baseline_comment(monkeypatch, tmp_path):
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: None)
    monkeypatch.setattr(
        review,
        "update_baseline_if_current",
        lambda ws: (True, "updated to `newsha`; the next daily run inherits this state"),
    )
    monkeypatch.setattr(review, "publish_review_outcome", lambda *args: None)
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    # The review outcome (/review) is the only top-level comment; baseline
    # updates stay on the job log instead of adding a second PR comment.
    assert comments == []


def test_resolve_review_pushes_nothing_when_the_agent_changes_nothing(monkeypatch, tmp_path):
    pushed = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: [])
    monkeypatch.setattr(review, "push_with_lease", lambda *args: pushed.append(args))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    assert pushed == []
    # A benign no-op still carries the diagnostics that prove the round was
    # really empty (and not an edit in a different checkout).
    assert comments and "made no code changes" in comments[0]
    assert "Diagnostics" in comments[0]
    assert (tmp_path / "no-changes.md").exists()


def test_resolve_review_fails_when_the_agent_claims_fixes_but_changed_nothing(monkeypatch, tmp_path):
    """A report that claims fixes over a clean tree is a lost round, not a no-op (PR 25072)."""
    pushed = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: [])
    monkeypatch.setattr(
        review,
        "load_resolution",
        lambda: {
            "items": [{"id": "F001", "status": "fixed", "note": "done"}],
            "summary": "applied the fixes",
        },
    )
    monkeypatch.setattr(review, "push_with_lease", lambda *args: pushed.append(args))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert pushed == []
    assert comments and "lost, not applied" in comments[0]
    assert (tmp_path / "no-changes.md").exists()


def test_resolve_review_retries_once_when_the_lint_gate_rejects(monkeypatch, tmp_path):
    """A surviving ruff error gets ONE bounded retry with the gate output in
    the prompt (PR 25714: two rounds failed byte-identically on a SIM105 whose
    auto-fix ruff itself marks unsafe — a blind re-run buys nothing)."""
    order = []
    prompts = []

    class _TracedAgentResult(_AgentResult):
        stdout = '{"e": 1}\n'

    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "run_agent",
        lambda prompt, ws, model=None: prompts.append(prompt) or _TracedAgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(
        review, "update_baseline_if_current", lambda ws: order.append("baseline") or (False, "not updated")
    )
    monkeypatch.setattr(review, "publish_review_outcome", lambda *args: order.append("publish"))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")
    gate_results = [(False, "SIM105 use contextlib.suppress"), (True, "")]

    def fake_gate(ws):
        return gate_results.pop(0)

    monkeypatch.setattr(review, "lint_gate", fake_gate)

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    assert order == ["push", "baseline", "publish"]
    assert len(prompts) == 2
    assert "ruff/pre-commit gate rejected" not in prompts[0]
    assert "ruff/pre-commit gate rejected" in prompts[1]
    assert "SIM105" in prompts[1]
    # The first round's evidence survives the retry.
    assert (tmp_path / "agent-trace.jsonl").exists()
    assert (tmp_path / "agent-trace-retry.jsonl").exists()


def test_resolve_review_gives_up_after_the_gate_retry_also_fails(monkeypatch, tmp_path):
    pushed = []
    comments = []
    calls = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "run_agent",
        lambda prompt, ws, model=None: calls.append(prompt) or _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: pushed.append("push"))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")
    monkeypatch.setattr(review, "lint_gate", lambda ws: (False, "SIM105 remains"))

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert len(calls) == 2
    assert "SIM105 remains" in calls[1]
    assert pushed == []
    assert comments and "still fail ruff" in comments[0]
    assert "one gate-retry round" in comments[0]


def test_resolve_review_gate_retry_opt_out_runs_single_shot(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIN2MAIN_REVIEW_GATE_RETRY", "0")
    calls = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "run_agent",
        lambda prompt, ws, model=None: calls.append(prompt) or _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")
    monkeypatch.setattr(review, "lint_gate", lambda ws: (False, "SIM105 remains"))

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert len(calls) == 1
    assert comments and "still fail ruff" in comments[0]
    assert "gate-retry" not in comments[0]


def test_resolve_review_folds_back_a_commit_the_agent_made_itself(monkeypatch, repo, tmp_path):
    """A self-committed fix must not be reported as "no code changes"."""
    order = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])

    def agent_commits(prompt, ws, model=None):
        (repo / "feature.py").write_text("value = 2\n")
        subprocess.check_output(["git", "-C", str(repo), "commit", "-qam", "agent commit"])
        return _AgentResult()

    monkeypatch.setattr(review, "run_agent", agent_commits)
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(review, "update_baseline_if_current", lambda ws: (False, "not updated"))
    monkeypatch.setattr(review, "publish_review_outcome", lambda *args: order.append("publish"))
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, repo, (), "alice") == 0
    assert order == ["push", "publish"]
    # The recovery unfolded the agent commit, so the harness's own commit on
    # top carries the fix into the pushed head.
    show = subprocess.check_output(["git", "-C", str(repo), "show", "HEAD:feature.py"], text=True)
    assert "value = 2" in show


def test_resolve_review_discards_ci_edits(monkeypatch, tmp_path):
    pushed = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [".github/workflows/pr_test.yaml"])
    monkeypatch.setattr(review, "changed_paths", lambda ws: [".github/workflows/pr_test.yaml"])
    monkeypatch.setattr(review, "push_with_lease", lambda *args: pushed.append(args))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert pushed == []
    assert comments and "CI configuration" in comments[0]


def test_resolve_review_reports_an_agent_failure(monkeypatch, tmp_path):
    comments = []
    failed = _AgentResult()
    failed.returncode = 2
    failed.stderr = "boom"
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: failed)
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert comments and "exit 2" in comments[0]


def test_resolve_review_reports_a_launch_failure(monkeypatch, tmp_path):
    comments = []

    def launch_error(prompt, ws, model=None):
        raise FileNotFoundError("opencode: No such file or directory")

    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", launch_error)
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert comments and "could not be launched" in comments[0]


# --- Pre-rebase (PR 25909: a stale branch fails CI no matter how good the fixes) ---


def test_resolve_review_conflict_only_pre_rebases_and_pushes(monkeypatch, tmp_path):
    order = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: {"ok": True, "mode": "rebased", "moved": True,
                    "base_sha": "f" * 40, "conflicts": ["a.py"], "rounds": 1,
                    "head": "n" * 40})
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(review, "update_baseline_if_current", lambda ws: (False, "not updated"))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    assert order == ["push"]
    assert comments and "no open AI-review findings" in comments[0]
    assert "rebased onto main@" in comments[0]


def test_resolve_review_pre_rebases_and_snapshots_after_the_rebase(monkeypatch, tmp_path):
    order = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: order.append("rebase") or {
            "ok": True, "mode": "rebased", "moved": True, "base_sha": "f" * 40,
            "conflicts": ["vllm_ascend/ops/foo.py"], "rounds": 1, "head": "n" * 40,
        },
    )
    # The CI snapshot must be taken AFTER the rebase: main-side .github/
    # changes it brings in are the baseline, not "agent CI edits".
    monkeypatch.setattr(
        review, "snapshot_ci_config",
        lambda ws: order.append("snapshot") or {})
    monkeypatch.setattr(
        review, "run_agent",
        lambda prompt, ws, model=None: order.append("agent") or _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(review, "update_baseline_if_current", lambda ws: (False, "not updated"))
    monkeypatch.setattr(review, "publish_review_outcome", lambda *args: order.append("publish"))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    assert order[:3] == ["rebase", "snapshot", "agent"]
    assert order[-2:] == ["push", "publish"]
    # A conflict the pre-rebase resolved is agent output on top of main —
    # the PR comment says so instead of leaving it hidden in the history.
    assert any("conflicts resolved" in body for body in comments)


def test_resolve_review_publishes_a_rebase_only_head_when_the_agent_changes_nothing(
        monkeypatch, tmp_path):
    order = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: {"ok": True, "mode": "rebased", "moved": True,
                    "base_sha": "f" * 40, "conflicts": [], "rounds": 1,
                    "head": "n" * 40})
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: [])
    monkeypatch.setattr(review, "load_resolution", lambda: {"items": [], "summary": ""})
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(review, "update_baseline_if_current", lambda ws: (False, "not updated"))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    assert order == ["push"]
    assert comments and "no review code changes were needed" in comments[0]
    assert "rebased onto main@" in comments[0]


def test_resolve_review_pushes_nothing_when_fixes_are_claimed_over_a_rebased_clean_tree(
        monkeypatch, tmp_path):
    """The rebase does not soften the PR-25072 hardening: a resolution that
    claims fixes over a clean tree fails loudly, pushing nothing at all."""
    pushed = []
    comments = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: {"ok": True, "mode": "rebased", "moved": True,
                    "base_sha": "f" * 40, "conflicts": [], "rounds": 1,
                    "head": "n" * 40})
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: [])
    monkeypatch.setattr(
        review, "load_resolution",
        lambda: {
            "items": [{"id": "F001", "status": "fixed", "note": "done"}],
            "summary": "applied the fixes",
        },
    )
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: pushed.append("push"))
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    assert pushed == []
    assert comments and "lost, not applied" in comments[0]


def test_resolve_review_stops_when_the_pre_rebase_cannot_be_resolved(monkeypatch, tmp_path):
    comments = []
    agent_prompts = []
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001"}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: {"ok": False, "mode": "conflict", "detail": "unresolvable",
                    "base_sha": "f" * 40, "moved": False})
    monkeypatch.setattr(
        review, "run_agent",
        lambda prompt, ws, model=None: agent_prompts.append(prompt) or _AgentResult())
    monkeypatch.setattr(review, "comment", lambda pr, body: comments.append(body))

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 1
    # The agent round is never burned on a branch that cannot verify.
    assert agent_prompts == []
    assert comments and "Run `/main2main --rebase` first" in comments[0]


def test_resolve_review_pre_rebase_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIN2MAIN_REVIEW_PRE_REBASE", "0")
    order = []
    monkeypatch.setattr(
        review, "pre_rebase",
        lambda ws: order.append("rebase") or {"ok": True, "moved": False})
    monkeypatch.setattr(review, "gh_json", lambda *args, **kwargs: pull())
    monkeypatch.setattr(review, "prepare_workspace", lambda ws, payload: "abc123")
    monkeypatch.setattr(review, "ai_findings", lambda pr, selected: [{"id": "F001", "comment_id": 1}])
    monkeypatch.setattr(review, "human_threads", lambda pr: [])
    monkeypatch.setattr(review, "run_agent", lambda prompt, ws, model=None: _AgentResult())
    monkeypatch.setattr(review, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(review, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(review, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(review, "push_with_lease", lambda ws, ref, sha: order.append("push"))
    monkeypatch.setattr(
        review, "update_baseline_if_current", lambda ws: order.append("baseline") or (False, "not updated")
    )
    monkeypatch.setattr(review, "publish_review_outcome", lambda *args: order.append("publish"))
    monkeypatch.setattr(review, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(review, "AGENT_SUMMARY_FILE", tmp_path / "guide.json")

    assert review.resolve_review(7, tmp_path / "ws", (), "alice") == 0
    assert "rebase" not in order
    assert order == ["push", "baseline", "publish"]
