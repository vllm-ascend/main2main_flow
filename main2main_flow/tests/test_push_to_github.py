"""Baseline ref + PR target wiring of push_to_github / flow.push_to_github."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from main2main_flow.scripts.utils import push_to_github


# ---- _push_via_proxy: pack-size guards (negotiation seed + 413 fallback) ----

def _ok(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")


def test_push_via_proxy_seeds_absent_remote_tip(monkeypatch,
                                                tmp_path: Path) -> None:
    # Fresh-mode histories lack the fork's destination tip; without it the
    # push pack degenerates to a full tree (HTTP 413 at the proxy).  A
    # shallow fetch of just that tip must happen before the push.
    (tmp_path / "r").mkdir()
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "ls-remote" in args:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="abc1234567890 refs/heads/b1\n", stderr="")
        if "cat-file" in args:
            seen["catfile_tip"] = args[-1]
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        if "fetch" in args:
            seen["seed"] = args
            return _ok(cmd)
        if "push" in args and "m2m-push" in args:
            seen["push"] = args
            return _ok(cmd)
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                   "HEAD:refs/heads/b1", "--force")
    assert seen["catfile_tip"].endswith("abc1234567890^{commit}")
    seed = seen["seed"]
    assert "--depth" in seed and "1" in seed
    assert "refs/heads/b1" in seed
    assert any("gh-proxy.test.osinfra.cn" in str(a) for a in seed)
    # The push itself still ran (after the seed).
    assert seen["push"]


def test_push_via_proxy_skips_seed_when_tip_present(monkeypatch,
                                                    tmp_path: Path) -> None:
    # Normal case: the client already has the remote tip — no seed fetch.
    (tmp_path / "r").mkdir()
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        calls.append(args)
        if "ls-remote" in args:
            return subprocess.CompletedProcess(
                cmd, 0, stdout="abc1234567890 refs/heads/b1\n", stderr="")
        if "cat-file" in args:
            return _ok(cmd)  # tip exists locally
        if "push" in args and "m2m-push" in args:
            return _ok(cmd)
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                   "HEAD:refs/heads/b1", "--force")
    assert not any("fetch" in c for c in calls)


def test_push_via_proxy_413_falls_back_to_direct(monkeypatch,
                                                 tmp_path: Path) -> None:
    # HTTP 413 from the proxy is deterministic (body-size rejection) — the
    # same refspec must be retried direct against github.com, whose
    # token-in-URL form bypasses the runner's insteadOf rewrite.
    (tmp_path / "r").mkdir()
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "push" in args and "m2m-push" in args:
            seen["proxy"] = args
            return subprocess.CompletedProcess(
                cmd, 128, stdout="",
                stderr="error: RPC failed; HTTP 413 curl 22 The requested "
                       "URL returned error: 413\n"
                       "fatal: the remote end hung up unexpectedly")
        direct = [a for a in args
                  if a.startswith("https://x-access-token:")
                  and a.endswith("@github.com/org/fork.git")]
        if "push" in args and direct:
            seen["direct_url"] = direct[0]
            return _ok(cmd)
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                   "HEAD:refs/heads/b1", "--force")
    assert "proxy" in seen
    assert seen["direct_url"] == "https://x-access-token:t0k@github.com/org/fork.git"


def test_push_via_proxy_418_falls_back_to_direct(monkeypatch,
                                                 tmp_path: Path) -> None:
    # HTTP 418 = the proxy WAF blocking the client outright (observed from
    # non-runner hosts).  Deterministic like 413 — same direct fallback.
    (tmp_path / "r").mkdir()
    seen: dict = {}

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "push" in args and "m2m-push" in args:
            seen["proxy"] = args
            return subprocess.CompletedProcess(
                cmd, 128, stdout="",
                stderr="fatal: unable to access 'https://gh-proxy.test"
                       ".osinfra.cn/https://github.com/org/fork.git/': "
                       "The requested URL returned error: 418\n")
        direct = [a for a in args
                  if a.startswith("https://x-access-token:")
                  and a.endswith("@github.com/org/fork.git")]
        if "push" in args and direct:
            seen["direct_url"] = direct[0]
            return _ok(cmd)
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                   "HEAD:refs/heads/b1", "--force")
    assert "proxy" in seen
    assert seen["direct_url"] == "https://x-access-token:t0k@github.com/org/fork.git"


def test_push_via_proxy_413_direct_failure_continues(monkeypatch,
                                                     tmp_path: Path) -> None:
    # Direct fallback failing (e.g. egress blocked) must not abort the
    # retry loop — later proxy attempts still happen.
    (tmp_path / "r").mkdir()
    proxy_pushes: list[int] = []

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "push" in args and "m2m-push" in args:
            proxy_pushes.append(len(proxy_pushes))
            return subprocess.CompletedProcess(
                cmd, 128, stdout="",
                stderr="error: RPC failed; HTTP 413 curl 22 "
                       "The requested URL returned error: 413")
        direct = [a for a in args
                  if a.startswith("https://x-access-token:")
                  and a.endswith("@github.com/org/fork.git")]
        if "push" in args and direct:
            return subprocess.CompletedProcess(
                cmd, 128, stdout="", stderr="Could not resolve host")
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github.time, "sleep", lambda s: None)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    with pytest.raises(subprocess.CalledProcessError):
        push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                       "HEAD:refs/heads/b1", "--force")
    assert len(proxy_pushes) == 6  # all proxy attempts were made


def test_push_via_proxy_rotates_to_gitcdn_on_transient_failure(
        monkeypatch, tmp_path: Path) -> None:
    # The runner's url.*.insteadOf rewrite (in-cluster git-cdn) is a second
    # push route discovered at runtime: after the first route fails with a
    # transient error, the next attempt must go through it.
    (tmp_path / "r").mkdir()
    remotes: list[str] = []
    last_url = [""]

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "--get-regexp" in args:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout="url.http://git-cdn.internal:8000/.insteadof "
                       "https://github.com/\n", stderr="")
        if "remote" in args and "add" in args:
            last_url[0] = args[-1]
            return _ok(cmd)
        if "push" in args and "m2m-push" in args:
            remotes.append(last_url[0])
            if len(remotes) == 1:
                return subprocess.CompletedProcess(
                    cmd, 128, stdout="", stderr="Could not resolve host")
            return _ok(cmd)
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                   "HEAD:refs/heads/b1", "--force")
    assert remotes[0].startswith(
        "https://x-access-token:t0k@gh-proxy.test.osinfra.cn/")
    assert remotes[1] == ("http://x-access-token:t0k@git-cdn.internal:8000/"
                          "https://github.com/org/fork.git")


def test_push_via_proxy_413_drops_proxy_route_for_gitcdn(
        monkeypatch, tmp_path: Path) -> None:
    # A 413 is deterministic (body-size rejection) — the offending route
    # must leave the rotation so later attempts stop burning on it.
    (tmp_path / "r").mkdir()
    remotes: list[str] = []
    last_url = [""]

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "--get-regexp" in args:
            return subprocess.CompletedProcess(
                cmd, 0,
                stdout="url.http://git-cdn.internal:8000/.insteadof "
                       "https://github.com/\n", stderr="")
        if "remote" in args and "add" in args:
            last_url[0] = args[-1]
            return _ok(cmd)
        if "push" in args and "m2m-push" in args:
            remotes.append(last_url[0])
            if last_url[0].startswith("https://x-access-token:t0k@gh-proxy"):
                return subprocess.CompletedProcess(
                    cmd, 128, stdout="",
                    stderr="error: RPC failed; HTTP 413 curl 22 The "
                           "requested URL returned error: 413")
            return _ok(cmd)
        direct = [a for a in args
                  if a.startswith("https://x-access-token:")
                  and a.endswith("@github.com/org/fork.git")]
        if "push" in args and direct:
            return subprocess.CompletedProcess(
                cmd, 128, stdout="", stderr="timeout")
        return _ok(cmd)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github.time, "sleep", lambda s: None)
    monkeypatch.setenv("GH_TOKEN", "t0k")
    push_to_github._push_via_proxy(tmp_path / "r", "org/fork",
                                   "HEAD:refs/heads/b1", "--force")
    gh = [r for r in remotes
          if r.startswith("https://x-access-token:t0k@gh-proxy")]
    cdn = [r for r in remotes if "git-cdn.internal" in r]
    assert len(gh) == 1   # dropped from the rotation after its 413
    assert len(cdn) >= 1  # rotation moved on and succeeded


def test_update_baseline_ref_default(monkeypatch, tmp_path: Path) -> None:
    pushed: list[tuple] = []
    monkeypatch.setattr(push_to_github, "_push_via_proxy",
                        lambda ascend, fork, refspec, *a: pushed.append(
                            (fork, refspec)))
    monkeypatch.delenv("MAIN2MAIN_BASELINE_REF", raising=False)
    push_to_github._update_baseline_ref(tmp_path, "fork/x", "main2main_auto_1")
    assert pushed == [("fork/x",
                       "main2main_auto_1:refs/heads/main2main_baseline")]


def test_update_baseline_ref_env_override(monkeypatch, tmp_path: Path) -> None:
    # Validation runs write a scratch ref so the production baseline
    # (main2main_baseline) stays untouched until the feature merges.
    pushed: list[tuple] = []
    monkeypatch.setattr(push_to_github, "_push_via_proxy",
                        lambda ascend, fork, refspec, *a: pushed.append(
                            (fork, refspec)))
    monkeypatch.setenv("MAIN2MAIN_BASELINE_REF", "main2main_baseline_test")
    push_to_github._update_baseline_ref(tmp_path, "fork/x", "main2main_auto_1")
    assert pushed == [("fork/x",
                       "main2main_auto_1:refs/heads/main2main_baseline_test")]


def test_update_baseline_ref_no_fork_skips(monkeypatch, tmp_path: Path) -> None:
    pushed: list[tuple] = []
    monkeypatch.setattr(push_to_github, "_push_via_proxy",
                        lambda ascend, fork, refspec, *a: pushed.append(
                            (fork, refspec)))
    push_to_github._update_baseline_ref(tmp_path, "", "main2main_auto_1")
    assert pushed == []


def test_flow_push_uses_pr_repo_override(monkeypatch) -> None:
    # GITHUB_REPO also drives the manual-review issue and the chained next
    # run; only the PR target moves to PR_REPO when set.
    captured: dict = {}

    def fake_push_and_create_pr(**kwargs):
        captured.update(kwargs)
        return "https://github.com/x/pr/1"

    from main2main_flow import flow as flow_mod
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.setenv("GITHUB_REPO", "org/issues-repo")
    monkeypatch.setenv("PR_REPO", "org/pr-repo")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        fake_push_and_create_pr)
    f = flow_mod.Main2MainFlow()
    assert f.push_to_github() == "https://github.com/x/pr/1"
    assert captured["github_repo"] == "org/pr-repo"


def test_flow_push_defaults_to_github_repo(monkeypatch) -> None:
    captured: dict = {}

    def fake_push_and_create_pr(**kwargs):
        captured.update(kwargs)
        return ""

    from main2main_flow import flow as flow_mod
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.setenv("GITHUB_REPO", "org/issues-repo")
    monkeypatch.delenv("PR_REPO", raising=False)
    monkeypatch.delenv("PR_DRAFT", raising=False)
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        fake_push_and_create_pr)
    f = flow_mod.Main2MainFlow()
    f.push_to_github()
    assert captured["github_repo"] == "org/issues-repo"
    assert captured["draft"] is False


def test_flow_push_pr_draft_env_still_allows_draft(monkeypatch) -> None:
    captured: dict = {}

    def fake_push_and_create_pr(**kwargs):
        captured.update(kwargs)
        return ""

    from main2main_flow import flow as flow_mod
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.setenv("GITHUB_REPO", "org/issues-repo")
    monkeypatch.delenv("PR_REPO", raising=False)
    monkeypatch.setenv("PR_DRAFT", "true")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        fake_push_and_create_pr)
    f = flow_mod.Main2MainFlow()
    f.push_to_github()
    assert captured["draft"] is True


def test_flow_push_skips_without_repo(monkeypatch) -> None:
    from main2main_flow import flow as flow_mod
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.delenv("GITHUB_REPO", raising=False)
    monkeypatch.delenv("PR_REPO", raising=False)
    f = flow_mod.Main2MainFlow()
    assert f.push_to_github() == "SKIP_PUSH"


# ---- _close_old_main2main_prs: keep the previous PR, close older ones ----

class _GhResult:
    """CompletedProcess-shaped stand-in for a mocked ``gh`` call."""

    def __init__(self, returncode: int = 0, stdout: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def test_close_keeps_previous_pr_and_closes_older_regardless_of_draft(monkeypatch) -> None:
    # New PRs are non-draft, so draft state is no longer a keep signal: the
    # newest old PR (previous daily PR) is retained, all older ones closed.
    prs = [
        {"number": 101, "title": "[Misc]feat: adapt to vLLM main (aaaaaaaa)", "isDraft": True},
        {"number": 102, "title": "[Misc]feat: adapt to vLLM main (bbbbbbbb)", "isDraft": False},
        {"number": 103, "title": "[Misc]feat: adapt to vLLM main (cccccccc)", "isDraft": False},
        {"number": 104, "title": "[Misc]feat: adapt to vLLM main (dddddddd)", "isDraft": False},
    ]
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        calls.append(args)
        if "pr" in args and "list" in args:
            return _GhResult(stdout=json.dumps(prs))
        return _GhResult()

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    push_to_github._close_old_main2main_prs("org/repo", "104")

    closed = [a for a in calls if "close" in a]
    assert sorted(a[a.index("close") + 1] for a in closed) == ["101", "102"]
    # The retained previous PR (#103) gets no close or "Superseded by" comment.
    assert not any("comment" in a and "103" in a for a in calls)
    # Closed PRs do get the superseded comment.
    assert any("comment" in a and "101" in a for a in calls)


def test_close_skips_when_pr_list_fails(monkeypatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _GhResult(returncode=1)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    push_to_github._close_old_main2main_prs("org/repo", "100")

    # A failed discovery list must not close anything.
    assert not any("close" in a for a in calls)


# ---- _delete_old_main2main_branches: open-PR head branches are protected ----

def test_delete_branches_keeps_open_pr_head(monkeypatch, tmp_path: Path) -> None:
    # The newest 3 auto branches survive via keep_n; the retained previous
    # PR's branch is the OLDEST and must still survive because its PR is open
    # (it is also non-draft since new PRs are created open).
    fork_branches = [
        "main2main_auto_20261207", "main2main_auto_20261206",
        "main2main_auto_20261205", "main2main_auto_20261204",
        "main2main_auto_20261203", "main2main_baseline",
    ]
    ready = [{"headRefName": "main2main_auto_20261203", "isDraft": False}]
    deleted: list[str] = []

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "pr" in args and "list" in args:
            return _GhResult(stdout=json.dumps(ready))
        if "api" in args:
            return _GhResult(stdout="\n".join(fork_branches))
        return _GhResult()

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github, "_push_via_proxy",
                        lambda ascend, fork, refspec, *a, **kw:
                        deleted.append(refspec))
    push_to_github._delete_old_main2main_branches(
        tmp_path, "org/fork", github_repo="org/repo", keep_n=3)

    # Newest 3 kept by keep_n, the open PR's old head kept by protection;
    # only the unprotected 20261204 goes.
    assert deleted == [":refs/heads/main2main_auto_20261204"]


def test_delete_branches_skips_when_open_pr_lookup_fails(monkeypatch, tmp_path: Path) -> None:
    # The protection query failed: deleting blindly could strand a merge
    # candidate, so the whole cleanup is skipped.
    deleted: list[str] = []

    def fake_run(cmd, **kwargs):
        args = list(cmd)
        if "pr" in args and "list" in args:
            return _GhResult(returncode=1)
        if "api" in args:
            return _GhResult(stdout="main2main_auto_20261207\nmain2main_auto_20261206\n")
        return _GhResult()

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github, "_push_via_proxy",
                        lambda ascend, fork, refspec, *a, **kw:
                        deleted.append(refspec))
    push_to_github._delete_old_main2main_branches(
        tmp_path, "org/fork", github_repo="org/repo", keep_n=0)

    assert deleted == []


def test_delete_branches_without_repo_keeps_legacy_path(monkeypatch, tmp_path: Path) -> None:
    # github_repo empty (e.g. ad-hoc local use): behave like the old cleanup.
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _GhResult(stdout="main2main_auto_20261207\n")

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github, "_push_via_proxy",
                        lambda ascend, fork, refspec, *a, **kw: None)
    push_to_github._delete_old_main2main_branches(tmp_path, "org/fork", keep_n=0)

    # No gh pr list happened, and the fork branch listing still ran.
    assert not any("list" in a for a in calls)
    assert any("api" in a and any("branches" in arg for arg in a) for a in calls)


# ---- _add_labels: a PR without the main2main label never runs CI, so the
# ---- failure is loud (PRs 25909/25840 waited days on a silent warning)


def _label_call(cmd, **kwargs):
    """Classify a mocked ``gh`` call from _add_labels/_labels_present."""
    args = list(cmd)
    if "POST" in args:
        return "post"
    if "-q" in args:  # the GET verification read-back
        return "get"
    raise AssertionError(f"unexpected gh call: {args}")


def test_add_labels_succeeds_on_the_first_post(monkeypatch) -> None:
    posts: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        if _label_call(cmd) == "post":
            posts.append(list(cmd))
            return _GhResult()
        raise AssertionError("a successful POST must not need the GET read-back")

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    assert push_to_github._add_labels("org/repo", "101", ["main2main"]) is None
    assert len(posts) == 1
    # --input - is REQUIRED: without it gh api sends a nil body → 422.
    assert "--input" in posts[0]


def test_add_labels_accepts_a_label_added_through_another_route(monkeypatch) -> None:
    # The labeler bot or a human may have added the label while the POSTs
    # were failing: the PR's actual state wins over the POST verdict.
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(_label_call(cmd, **kwargs))
        if _label_call(cmd) == "post":
            return _GhResult(returncode=1)
        return _GhResult(stdout="main2main\n")

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github.time, "sleep", lambda s: None)

    assert push_to_github._add_labels("org/repo", "101", ["main2main"]) is None
    # three POST attempts, then the GET verification
    assert calls == ["post", "post", "post", "get"]


def test_add_labels_fails_loudly_when_the_label_stays_missing(monkeypatch) -> None:
    calls: list[str] = []

    def fake_run(cmd, **kwargs):
        calls.append(_label_call(cmd, **kwargs))
        if _label_call(cmd) == "post":
            return _GhResult(returncode=1)
        return _GhResult(stdout="")  # GET works, the PR has no labels

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github.time, "sleep", lambda s: None)

    error = push_to_github._add_labels("org/repo", "101", ["main2main"])
    assert error is not None
    assert "main2main" in error
    assert calls == ["post", "post", "post", "get"]


def test_labels_present_treats_an_unreadable_list_as_all_missing(monkeypatch) -> None:
    # An unreadable GET cannot prove a label is there, so it reports every
    # requested label as missing — silence never reads as success.
    monkeypatch.setattr(
        push_to_github.subprocess, "run",
        lambda cmd, **kwargs: _GhResult(returncode=1))

    assert push_to_github._labels_present("org/repo", "101", ["main2main"]) == ["main2main"]


# ---- _comment_pr_command / _label_and_request_review: a new PR runs AI
# ---- review first (ai-review label + /review comment), not /ci run ----


def test_comment_pr_command_posts_slash_command(monkeypatch) -> None:
    calls: list[dict] = []

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": list(cmd), "input": kwargs.get("input")})
        return _GhResult()

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    assert push_to_github._comment_pr_command("org/repo", "101", "/review") is None
    assert len(calls) == 1
    assert "/repos/org/repo/issues/101/comments" in calls[0]["cmd"]
    assert json.loads(calls[0]["input"]) == {"body": "/review"}


def test_comment_pr_command_retries_then_succeeds(monkeypatch) -> None:
    results = [_GhResult(returncode=1), _GhResult()]

    def fake_run(cmd, **kwargs):
        return results.pop(0)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github.time, "sleep", lambda s: None)
    assert push_to_github._comment_pr_command("org/repo", "101", "/review") is None
    assert results == []


def test_comment_pr_command_fails_loudly_after_three_attempts(monkeypatch) -> None:
    attempts: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        attempts.append(list(cmd))
        return _GhResult(returncode=1)

    monkeypatch.setattr(push_to_github.subprocess, "run", fake_run)
    monkeypatch.setattr(push_to_github.time, "sleep", lambda s: None)
    error = push_to_github._comment_pr_command("org/repo", "101", "/review")
    assert error is not None
    assert "/review" in error
    assert len(attempts) == 3


def test_label_and_request_review_skips_comment_when_label_fails(monkeypatch) -> None:
    calls: list[str] = []
    labels_seen: list[list[str]] = []
    monkeypatch.setattr(
        push_to_github, "_add_labels",
        lambda repo, pr, labels: labels_seen.append(list(labels)) or "label error")
    monkeypatch.setattr(
        push_to_github, "_comment_pr_command",
        lambda repo, pr, command="/review": calls.append(command) or None)
    assert push_to_github._label_and_request_review(
        "org/repo", "101", ["main2main"]) == "label error"
    assert calls == []
    assert labels_seen == [["main2main", "ai-review"]]


def test_label_and_request_review_adds_ai_review_and_comments_review(monkeypatch) -> None:
    calls: list[str] = []
    labels_seen: list[list[str]] = []
    monkeypatch.setattr(
        push_to_github, "_add_labels",
        lambda repo, pr, labels: labels_seen.append(list(labels)) or None)
    monkeypatch.setattr(
        push_to_github, "_comment_pr_command",
        lambda repo, pr, command="/review": calls.append(command) or None)
    assert push_to_github._label_and_request_review(
        "org/repo", "101", ["main2main"]) is None
    assert labels_seen == [["main2main", "ai-review"]]
    assert calls == ["/review"]
