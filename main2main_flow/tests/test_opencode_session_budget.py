"""Session-budget pins: a runaway session kill is FINAL (no retry loop).

run 34018086282: attempt-1 burned 80min — a 60min total-timeout kill whose
rc=-9 was then retried as a "hard failure" with a continue prompt, giving a
second full session.  User requirement 2026-09-06: adapt/fix sessions must
stay within ~20min — met by SKILL/lessons arrangement, NOT by a 20min kill.
The wall cap stays at its 60min
runaway-backstop value; what this file pins is that a kill never triggers
a retry (the mechanism that actually made the system unusable).
"""
import json
import subprocess
import threading
from types import SimpleNamespace

from main2main_flow.scripts.agent import opencode_adapter as oa


def _init_repo(tmp_path):
    repo = tmp_path / "ascend"
    repo.mkdir()
    for args in (["git", "init", "-q"],
                 ["git", "config", "user.email", "t@t"],
                 ["git", "config", "user.name", "t"]):
        subprocess.run(args, cwd=repo, check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _inputs(tmp_path, repo):
    return {
        "role": "adapter", "mode": "adapt", "step_id": "step-1",
        "is_last_step": "false", "start_commit": "a", "end_commit": "b",
        "error_logs": "", "vllm_report_context": "x", "flow_repo": "/f",
        "ascend_path": str(repo), "vllm_path": "/v", "release_tag": "v1",
        "patch_path": "/p.diff", "step_summary_path": "/s.md",
        "step_dir": str(tmp_path), "code_structure_guide_file": "g.md",
        "changed_files_path": "/c.txt", "previous_step_summary_path": "/ps.md",
        "commits_path": "/upstream_commits.md",
    }


def test_session_budget_default_is_runaway_backstop(monkeypatch):
    # 60min backstop — the ~20min target is met by work arrangement, not a kill
    monkeypatch.delenv("MAIN2MAIN_ADAPTER_TIMEOUT_MINUTES", raising=False)
    assert oa._TIMEOUT_MINUTES == 60


def test_session_token_rotation_threshold_and_disable(monkeypatch):
    monkeypatch.delenv("MAIN2MAIN_SESSION_TOKEN_LIMIT", raising=False)
    assert oa._SESSION_TOKEN_LIMIT == 750000
    monkeypatch.setattr(oa, "_SESSION_TOKEN_SIZES",
                        {"at-limit": 750000, "over-limit": 751660})

    assert oa._session_for_independent_call("at-limit") == "at-limit"
    assert oa._session_for_independent_call("over-limit") == ""
    monkeypatch.setattr(oa, "_SESSION_TOKEN_LIMIT", 0)
    assert oa._session_for_independent_call("over-limit") == "over-limit"


def test_adapter_rotates_oversized_session_at_call_boundary(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    sessions = []
    monkeypatch.setattr(oa, "_SESSION_TOKEN_SIZES", {"sess-old": 800001})

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        sessions.append(session_id)
        return (["json-event"], None, "sess-new", 0, None)

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_adapter(_inputs(tmp_path, repo),
                                     session_id="sess-old")

    assert sessions == [""]  # no --session is sent for the old conversation
    assert result.session_id == "sess-new"


def test_review_rotates_oversized_session_at_call_boundary(monkeypatch):
    sessions = []
    monkeypatch.setattr(oa, "_SESSION_TOKEN_SIZES", {"qa-old": 800001})

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        sessions.append(session_id)
        return (["review"], None, "qa-new", 0, None)

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_review("review", session_id="qa-old")

    assert sessions == [None]
    assert result == ("review", "qa-new")


def test_total_timeout_is_final_no_retry(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    calls = []

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        calls.append(1)
        return (["json-event"], "total_timeout", "sess-1", -9)

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_adapter(_inputs(tmp_path, repo))
    assert len(calls) == 1  # no continue-prompt retry after a budget kill
    assert result.session_id == "sess-1"
    assert result.is_noop is True  # clean repo → partial-work detection intact


def test_stale_timeout_still_continues(monkeypatch, tmp_path):
    # A stalled session keeps its continue-retries, even above the rotation
    # threshold: proactive rotation belongs only at the next independent call.
    repo = _init_repo(tmp_path)
    sessions = []
    monkeypatch.setattr(oa, "_SESSION_TOKEN_SIZES", {"sess-1": 800001})

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        sessions.append(session_id)
        if len(sessions) == 1:
            return (["json-event"], "stale_timeout", "sess-1", -9)
        return (["json-event"], None, "sess-1", 0)

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    oa.run_opencode_adapter(_inputs(tmp_path, repo))
    assert sessions == ["", "sess-1"]


# --- provider rejections (run 47376794639) ---------------------------------
#
# The gate's five fix rounds all died with HTTP 400 "Input exceeds the
# context limit (1048568 tokens)" on the run-long shared session.  Each
# rejection was then retried three times with a continue prompt, so every
# round burned ~19min of reduced statics for zero edits and the run shipped
# no PR.  These pins: a context-limit rejection drops the session and
# retries ONCE fresh; any non-retryable error is final; the caller is told
# via ``fatal_reason`` so it never reads this as a no-op.

def test_context_limit_resets_session_once_then_succeeds(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    sessions: list[str | None] = []

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        sessions.append(session_id)
        if len(sessions) == 1:
            return (["error-event"], "context_limit", "sess-old", 1,
                    {"message": "Input exceeds the context limit "
                                "(1048568 tokens).", "retryable": False,
                     "status_code": 400})
        return (["json-event"], None, "sess-new", 0, None)

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_adapter(_inputs(tmp_path, repo),
                                     session_id="sess-old")

    assert sessions == ["sess-old", ""]  # the second call opens a FRESH session
    assert len(sessions) == 2              # exactly one reset, no stale retries
    assert result.session_id == "sess-new"
    assert result.fatal_reason == ""


def test_non_retryable_api_error_is_final(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    calls: list[int] = []

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        calls.append(1)
        return (["error-event"], "fatal_api", "sess-1", 1,
                {"message": "Unauthorized", "retryable": False,
                 "status_code": 401})

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_adapter(_inputs(tmp_path, repo))

    assert len(calls) == 1  # no continue-prompt retries on a dead request
    assert result.fatal_reason.startswith("fatal_api:")
    assert "Unauthorized" in result.fatal_reason
    assert result.is_noop is True


def test_context_limit_after_reset_reports_fatal_and_drops_session(
        monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    calls: list[int] = []

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        calls.append(1)
        return (["error-event"], "context_limit", f"sess-{len(calls)}", 1,
                {"message": "Input exceeds the context limit (900000 tokens).",
                 "retryable": False, "status_code": 400})

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_adapter(_inputs(tmp_path, repo),
                                     session_id="sess-old")

    assert len(calls) == 2                       # one reset, then give up
    assert result.fatal_reason.startswith("context_limit:")
    assert result.session_id == ""               # poisoned session not reused


def test_error_logs_inline_is_capped(tmp_path):
    repo = _init_repo(tmp_path)
    logs = []
    for i in range(4):
        path = tmp_path / f"err-{i}.log"
        path.write_text("y" * 30000, encoding="utf-8")
        logs.append(str(path))
    inputs = _inputs(tmp_path, repo)
    inputs["error_logs"] = json.dumps(logs)

    prompt, _refs = oa._build_prompt(inputs)

    assert "chars of error logs" in prompt
    # SKILL.md + capped logs; unbounded inlining would be ~120k chars here.
    assert len(prompt) < oa._ERROR_INLINE_TOTAL_LIMIT + 60000


# --- prompt-build robustness ---------------------------------------------
#
# SKILL.md is shared across call sites; a placeholder any caller omits must
# never KeyError the run, and an empty commits_path must render a skip.

def test_build_prompt_tolerates_missing_commits_path(tmp_path):
    repo = _init_repo(tmp_path)
    inputs = _inputs(tmp_path, repo)
    inputs.pop("commits_path")

    prompt, _refs = oa._build_prompt(inputs)

    # setdefault fallback → empty path; no placeholder survives.
    assert "{commits_path}" not in prompt


def test_build_prompt_unknown_missing_key_renders_marker(tmp_path):
    repo = _init_repo(tmp_path)
    inputs = _inputs(tmp_path, repo)
    inputs.pop("patch_path")  # not covered by a setdefault fallback

    prompt, _refs = oa._build_prompt(inputs)

    assert "(missing context value: patch_path)" in prompt


def test_build_prompt_empty_commits_path_skips_dispositions(tmp_path):
    repo = _init_repo(tmp_path)
    inputs = _inputs(tmp_path, repo)
    inputs["commits_path"] = ""

    prompt, _refs = oa._build_prompt(inputs)

    assert "required when a per-step commit list exists" in prompt
    assert "An empty commit list" in prompt
    assert "{commits_path}" not in prompt  # every placeholder was substituted


# --- no-edit watchdog (run 48621545587) -------------------------------------
#
# Gate round 4 made its 6 edits by 23:19 and then spent 45min on 133
# read-only bash calls (ut_check semantics, reduced-scope probing, ...)
# until the 60min wall cap killed it; round 5 redid the same edit in 3.6min
# from a fresh session.  The stale checks cannot see this: progress events
# keep flowing the whole time.  The watchdog only arms AFTER the session's
# first tree edit, so a slow read-then-write start (the healthy rounds took
# 1.6–10.6min to their first edit) is never touched.

def test_no_edit_watchdog_default(monkeypatch):
    monkeypatch.delenv("MAIN2MAIN_ADAPTER_NO_EDIT_MINUTES", raising=False)
    assert oa._NO_EDIT_SECONDS == 15 * 60


def test_mutation_event_detection():
    def ev(tool):
        return {"type": "tool_use", "part": {"tool": tool}}

    assert oa._is_mutation_event(ev("edit"))
    assert oa._is_mutation_event(ev("Write"))   # opencode casing varies
    assert not oa._is_mutation_event(ev("read"))
    assert not oa._is_mutation_event(ev("bash"))
    # A text event mentioning "edit" is not an edit.
    assert not oa._is_mutation_event(
        {"type": "text", "part": {"tool": "edit"}})


def test_no_progress_timeout_is_final(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    calls: list[int] = []

    def fake_run_once(prompt, log_path, raw_path, stderr_path,
                      session_id=None, model=None):
        calls.append(1)
        return (["json-event"], "no_progress_timeout", "sess-1", -9)

    monkeypatch.setattr(oa, "_run_once", fake_run_once)
    result = oa.run_opencode_adapter(_inputs(tmp_path, repo))

    assert len(calls) == 1        # resuming would only buy more reading
    # It ran and may have edited: not the "adapter never ran" fatal shape.
    assert result.fatal_reason == ""


class _FakeStdout:
    """Iterator that yields canned JSONL then blocks like a live process."""

    def __init__(self, lines):
        self._lines = list(lines)
        self._stopped = threading.Event()

    def __iter__(self):
        yield from self._lines
        self._stopped.wait(30)

    def stop(self):
        self._stopped.set()


class _FakeProc:
    def __init__(self, lines):
        self.stdout = _FakeStdout(lines)
        self.stdin = None
        self.returncode = -9

    def kill(self):
        self.stdout.stop()

    def wait(self, timeout=None):
        self.stdout.stop()
        return self.returncode


def test_run_once_kills_a_session_that_stops_editing(monkeypatch, tmp_path):
    def line(tool):
        return json.dumps({"type": "tool_use", "sessionID": "s",
                           "part": {"tool": tool,
                                    "state": {"status": "completed"}}}) + "\n"

    proc = _FakeProc([line("edit"), line("read")])
    monkeypatch.setattr(
        oa.subprocess, "run",
        lambda *a, **k: SimpleNamespace(stdout="--auto", stderr="",
                                        returncode=0))
    monkeypatch.setattr(oa.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(oa, "_NO_EDIT_SECONDS", 0.05)

    _lines, reason, _sid, _rc, _api = oa._run_once(
        "prompt", tmp_path / "opencode.log", None, None)

    assert reason == "no_progress_timeout"


def test_run_once_tracks_latest_step_finish_per_session(monkeypatch, tmp_path):
    def finish(session_id, tokens):
        return json.dumps({"type": "step_finish", "sessionID": session_id,
                           "part": {"tokens": tokens}}) + "\n"

    proc = _FakeProc([
        finish("a", {"total": 500, "input": 9999}),
        finish("b", {"input": 100, "cache": {"read": 200, "write": 300},
                     "output": 400}),
        finish("a", {"input": 1, "cache": {"read": 2, "write": 3},
                     "output": 4}),
        # Invalid samples never erase the last valid size or leak across IDs.
        finish("a", {"total": "invalid"}),
        finish("b", {"input": "invalid", "cache": {"read": 2, "write": 3},
                     "output": 4}),
        json.dumps({"type": "step_finish", "part": {"tokens": {"total": 9999}}}) + "\n",
    ])
    proc.stdout.stop()
    monkeypatch.setattr(
        oa.subprocess, "run",
        lambda *a, **k: SimpleNamespace(stdout="--auto", stderr="",
                                        returncode=0))
    monkeypatch.setattr(oa.subprocess, "Popen", lambda *a, **k: proc)
    monkeypatch.setattr(oa, "_SESSION_TOKEN_SIZES", {})

    oa._run_once("prompt", tmp_path / "opencode.log", None, None)

    assert oa._SESSION_TOKEN_SIZES == {"a": 10, "b": 1000}
