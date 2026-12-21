# Copyright (c) 2026 vLLM Ascend contributors. Apache-2.0.
"""Patrol decision tests for the main2main PR maintenance workflow."""

import base64
import json
import zlib

import pytest
from main2main_flow.pr_maintenance import patrol
from main2main_flow.pr_maintenance import policy


def pull(**changes):
    payload = {
        "number": 7,
        "state": "open",
        "labels": [{"name": "main2main"}],
        "user": {"login": "submitter-dev"},
        "head": {
            "repo": {"full_name": "submitter-dev/vllm-ascend"},
            "ref": "main2main_auto",
            "sha": "a" * 40,
        },
        "mergeable": False,
        "mergeable_state": "clean",
    }
    return payload | changes


def summary_comment(state):
    raw = json.dumps(state, separators=(",", ":")).encode()
    encoded = base64.b64encode(zlib.compress(raw)).decode("ascii")
    body = (
        f"{policy.AI_REVIEW_SUMMARY_MARKER}\n\nvisible"
        f"{policy.AI_REVIEW_STATE_DATA}{encoded}\n-->"
    )
    return {"body": body}


def review_state(head="a" * 40, findings=None):
    return {"head": head, "findings": findings or []}


def suite_status(context, state="failure", updated_at="2026-12-21T00:00:00Z"):
    return {
        "context": context,
        "state": state,
        "updated_at": updated_at,
        "target_url": "https://github.com/o/r/actions/runs/42/job/1",
    }


def e2e_status(state="failure", updated_at="2026-12-21T00:00:00Z"):
    return suite_status("ci-e2e-main2main", state, updated_at)


def basic_status(state="failure", updated_at="2026-12-21T00:00:00Z"):
    return suite_status("ci-basic", state, updated_at)


# --- Review state parsing ---


def test_parse_review_state_reads_compressed_summary_and_skips_finding_blocks():
    finding_thread = {"body": "<!-- ai-review-finding -->\nblah\n<!-- ai-review-state\nAAAA\n-->"}
    state_comment = summary_comment(review_state(findings=[{"id": "F001", "status": "open"}]))
    assert policy.parse_review_state([finding_thread, state_comment])["findings"][0]["id"] == "F001"


# --- Busy guards ---


def test_busy_reason_pending_status(monkeypatch):
    monkeypatch.setattr(patrol, "pushed_recently", lambda p: False)
    statuses = {"ai-review": {"context": "ai-review", "state": "pending"}}
    assert "pending status ai-review" in patrol.busy_reason(pull(), statuses)


def test_busy_reason_active_pr_run_matches_pr_number(monkeypatch):
    monkeypatch.setattr(patrol, "pushed_recently", lambda p: False)
    monkeypatch.setenv("GITHUB_RUN_ID", "999")

    def fake_runs(workflow):
        if workflow == patrol.PR_TEST_WORKFLOW:
            return [{"id": "1", "status": "in_progress", "display_title": "PR CI · e2e · PR #7"}]
        return []

    monkeypatch.setattr(patrol, "_active_runs", fake_runs)
    assert "active pr_test.yaml run 1" in patrol.busy_reason(pull(), {})


def test_busy_reason_ignores_current_patrol_run(monkeypatch):
    monkeypatch.setattr(patrol, "pushed_recently", lambda p: False)
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    monkeypatch.setattr(
        patrol, "_active_runs",
        lambda workflow: [{"id": "123", "status": "in_progress", "display_title": "Main2Main patrol PR #7"}],
    )
    assert patrol.busy_reason(pull(), {}) == ""


# --- Fixed precedence ---


def test_choose_action_busy_wins_over_everything():
    decision = patrol.choose_action(
        pull(mergeable_state="dirty"), {"ci-e2e-main2main": e2e_status()},
        [], busy="pending status ci-e2e-main2main", failure_kind="fix",
    )
    assert decision["action"] == ""


def test_choose_action_open_finding_requests_resolve_review():
    state = review_state(findings=[{"id": "F001", "status": "open"}])
    comments = [summary_comment(state)]
    decision = patrol.choose_action(pull(), {}, comments)
    assert decision["action"] == "resolve-review"
    assert decision["command"] == "/pr main2main --resolve-review"


def test_choose_action_ignores_stale_head_findings():
    state = review_state(head="b" * 40, findings=[{"id": "F001", "status": "open"}])
    decision = patrol.choose_action(pull(), {}, [summary_comment(state)])
    assert decision["action"] == ""


def test_choose_action_conflict_waits_for_ai_review():
    assert patrol.choose_action(pull(mergeable_state="dirty"), {}, [])["action"] == ""


def test_choose_action_conflict_requests_rebase():
    statuses = {"ai-review": {"context": "ai-review", "state": "success"}}
    decision = patrol.choose_action(pull(mergeable_state="dirty"), statuses, [])
    assert decision["action"] == "rebase"
    assert decision["command"] == "/pr main2main --rebase"


@pytest.mark.parametrize("context", ["ci-basic", "ci-e2e-main2main"])
@pytest.mark.parametrize(
    ("failure_kind", "action", "command"),
    [
        ("rerun", "ci-rerun", "/ci rerun"),
        ("fix", "fix", "/pr main2main --fix"),
        ("rebase", "rebase", "/pr main2main --rebase"),
    ],
)
def test_choose_action_routes_suite_failure(context, failure_kind, action, command):
    statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        context: suite_status(context),
    }
    decision = patrol.choose_action(pull(), statuses, [], failure_kind=failure_kind)
    assert decision["action"] == action
    assert decision["command"] == command
    assert context in decision["reason"]


@pytest.mark.parametrize("context", ["ci-basic", "ci-e2e-main2main"])
def test_choose_action_unknown_suite_failure_does_nothing(context):
    statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        context: suite_status(context),
    }
    decision = patrol.choose_action(pull(), statuses, [], failure_kind="")
    assert decision["action"] == ""
    assert context in decision["reason"]


def test_choose_action_ci_basic_failure_beats_existing_ci_run_marker():
    head = "a" * 40
    comments = [{"body": f"/ci run\n\n{patrol._marker(head, 'ci-run')}"}]
    statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        "ci-basic": basic_status(),
    }
    decision = patrol.choose_action(pull(), statuses, comments, failure_kind="fix")
    assert decision["action"] == "fix"
    assert decision["command"] == "/pr main2main --fix"


def test_choose_action_ci_basic_fix_is_deduped_by_head():
    head = "a" * 40
    comments = [{"body": f"/pr main2main --fix\n\n{patrol._marker(head, 'fix')}"}]
    statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        "ci-basic": basic_status(),
    }
    assert patrol.choose_action(pull(), statuses, comments, failure_kind="fix")["action"] == ""


def test_choose_action_ci_run_after_review_cleared():
    statuses = {"ai-review": {"context": "ai-review", "state": "success"}}
    decision = patrol.choose_action(pull(), statuses, [])
    assert decision["action"] == "ci-run"
    assert decision["command"] == "/ci run"
    assert decision["extra_markers"]
    assert "review-cleared" in decision["extra_markers"][0]


def test_choose_action_ci_run_waits_for_review():
    decision = patrol.choose_action(pull(), {}, [])
    assert decision["action"] == ""


def test_choose_action_ci_run_not_repeated_after_success():
    statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        "ci-e2e-main2main": e2e_status("success"),
    }
    assert patrol.choose_action(pull(), statuses, [])["action"] == ""


# --- Dedup markers ---


def test_dedup_marker_blocks_same_head_and_action(monkeypatch):
    posted = []
    monkeypatch.setattr(patrol, "comment", lambda pr, body: posted.append(body))
    patrol.post_command(7, "/pr main2main --rebase", "rebase", "a" * 40)
    assert posted[0].splitlines()[0] == "/pr main2main --rebase"
    assert "<!-- main2main-patrol head=" + "a" * 40 + " action=rebase -->" in posted[0]

    comments = [{"body": posted[0]}]
    assert patrol.choose_action(pull(mergeable_state="dirty"), {}, comments)["action"] == ""


def test_ci_rerun_dedup_is_keyed_by_failure_attempt():
    status = e2e_status(updated_at="2026-12-21T00:00:00Z")
    statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        "ci-e2e-main2main": status,
    }
    first = patrol.choose_action(pull(), statuses, [], failure_kind="rerun")
    assert first["action"] == "ci-rerun"
    comments = [{"body": f"/ci rerun\n\n{patrol._marker('a' * 40, 'ci-rerun', first['key'])}"}]
    assert patrol.choose_action(pull(), statuses, comments, failure_kind="rerun")["action"] == ""
    newer = dict(status, updated_at="2026-12-21T02:00:00Z")
    newer_statuses = {
        "ai-review": {"context": "ai-review", "state": "success"},
        "ci-e2e-main2main": newer,
    }
    assert patrol.choose_action(
        pull(), newer_statuses, comments, failure_kind="rerun"
    )["action"] == "ci-rerun"


def test_review_cleared_marker_survives_new_head():
    head = "c" * 40
    comments = [{"body": f"<!-- main2main-patrol head={head} action=review-cleared -->"}]
    decision = patrol.choose_action(pull(head={"repo": {"full_name": "submitter-dev/vllm-ascend"}, "ref": "b", "sha": head}), {}, comments)
    assert decision["action"] == "ci-run"


# --- Failure classification ---


class _Monitor:
    def __init__(self, classes):
        self.classes = list(classes)

    def classify_log(self, text):
        return self.classes.pop(0)


@pytest.mark.parametrize(
    ("classes", "expected"),
    [
        (["infra"], "rerun"),
        (["content"], "fix"),
        (["rebase"], "rebase"),
        (["csrc"], "rebase"),
        (["unknown"], ""),
        (["infra", "unknown"], ""),
        (["infra", "content"], "fix"),
    ],
)
def test_classify_suite_failures(monkeypatch, tmp_path, classes, expected):
    jobs = [
        {"name": f"job{i}", "job_id": str(i), "run_id": "42", "conclusion": "failure"}
        for i in range(len(classes))
    ]
    monkeypatch.setattr(patrol.fix, "_failed_from_run", lambda repo, rid: jobs)
    monkeypatch.setattr(patrol.fix, "_download_job_log", lambda repo, job_id, dest: ("log", ""))
    monkeypatch.setattr(patrol.fix, "_monitor", lambda: _Monitor(classes))
    assert patrol.classify_suite_failures(7, "a" * 40, [basic_status()]) == expected


def test_run_patrol_routes_ci_basic_failure_to_fix(monkeypatch, capsys):
    pr_pull = pull()
    monkeypatch.setattr(patrol, "latest_open_pr", lambda: pr_pull)
    monkeypatch.setattr(patrol, "issue_comments", lambda pr: [])
    monkeypatch.setattr(
        patrol.fix, "_commit_statuses",
        lambda repo, sha: [
            {"context": "ai-review", "state": "success"},
            basic_status(),
        ],
    )
    monkeypatch.setattr(patrol, "busy_reason", lambda p, s: "")
    classified = []
    monkeypatch.setattr(
        patrol, "classify_suite_failures",
        lambda pr, sha, statuses: classified.append(statuses) or "fix",
    )
    posted = []
    monkeypatch.setattr(patrol, "post_command", lambda *a, **kw: posted.append((a, kw)))

    assert patrol.run_patrol() == 0
    assert classified and classified[0][0]["context"] == "ci-basic"
    assert posted and posted[0][0][1] == "/pr main2main --fix"
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["action"] == "fix"


def test_run_patrol_posts_command_and_prints_json(monkeypatch, capsys):
    pr_pull = pull()
    monkeypatch.setattr(patrol, "latest_open_pr", lambda: pr_pull)
    monkeypatch.setattr(patrol, "issue_comments", lambda pr: [])
    monkeypatch.setattr(
        patrol.fix, "_commit_statuses",
        lambda repo, sha: [{"context": "ai-review", "state": "success"}],
    )
    monkeypatch.setattr(patrol, "busy_reason", lambda p, s: "")
    posted = []
    monkeypatch.setattr(patrol, "post_command", lambda *a, **kw: posted.append((a, kw)))

    assert patrol.run_patrol() == 0
    assert posted and posted[0][0][1] == "/ci run"
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["action"] == "ci-run"
