# AGENTS.md

Main2Main flow that automates vllm-ascend's main2main upgrade against upstream vLLM. Drives an external `opencode run` subprocess as the AI adapter; everything else is deterministic Python.

## Run

Install once: `pip install -e .`

Real entrypoint is `Main2MainFlow` in `main2main_flow/flow.py`. Install and run:

```bash
pip install -e .
kickoff --vllm-path <path|url> --vllm-ascend-path <path|url> [--target-commit SHA]
```

Both repos must be real git checkouts (or HTTPS URLs that will be cloned into `workspace/repos/`). vllm HEAD is the implicit target unless `--target-commit` is given.

## Layout

- `main2main_flow/flow.py` — the Flow; node order: `initialize → _warmup_mega_moe → analyze_commit_and_plan_step → process_steps (per-step _ai_analysis + _run_e2e_test, then _final_quality_gate with the wide gate e2e + release smoke) → generate_final_post → persist_lessons → push_to_github`. Routing uses string signals defined in `scripts/utils/utils.py` (`HasCommit`, `HasNoCommit`, `UpgradeCompleted`, `UpgradeFailed`). Two early exits: `HasNoCommit` (nothing to adapt) and `current_step == 0` after process_steps (no PR — nothing passed e2e).
- `main2main_flow/cli.py` — CLI entry point (`kickoff`).
- `main2main_flow/agents/` — agent SKILL.md files and per-role reference docs consumed by opencode. Each role is a self-contained directory:
  - `adapter/SKILL.md` + `adapter/reference/` — adapt and fix modes (MCP is PRIMARY, grep is FALLBACK)
  - `adapter-qa/SKILL.md` + `adapter-qa/reference/` — independent reviewer
  - `description-fill/SKILL.md` — read-only analysis for PR-description file attribution
- `main2main_flow/scripts/agent/opencode_adapter.py` — spawns `opencode run --format json --dangerously-skip-permissions`, streams JSONL, 60 min total / 5 min stale / 10 min event-stale timeouts (all kills FINAL — no continue-prompt retry, which once turned a 60 min cap into an 80 min attempt), supports `--session` for persistent sessions. A **no-edit watchdog** (`MAIN2MAIN_ADAPTER_NO_EDIT_MINUTES`, default 15) arms on the session's first `edit`/`write`/`patch` event and kills it when the tree then goes untouched for the window: gate round 4 of run 48621545587 edited by 23:19 and spent 45 min on 133 read-only bash calls until the 60 min cap, while every healthy round of that run finished within 1.1 min of its last edit (round 5 did the same work in 3.6 min). Two API-rejection rules (run 47376794639: the run-long session hit 1,048,568 tokens, 24 identical HTTP 400s across the gate's 5 fix rounds, zero edits, no PR): a `context_limit` 400 drops the session and retries **once** with the base prompt (`_MAX_SESSION_RESETS = 1`), any other non-retryable 4xx stops immediately, and both set `AdaptResult.fatal_reason` ("the adapter never ran") which callers must never read as a no-op. Inlined `error_logs` are head/tail capped at `_ERROR_INLINE_TOTAL_LIMIT` (60k chars) while the files on disk stay complete for `submit_gate_lesson`.
- `main2main_flow/scripts/utils/` — deterministic helpers and shared utilities:
  - `utils.py` — filename constants, git helpers (`run_git` decodes leniently — a non-UTF-8 `git diff` must never raise; `run_git_bytes` is the byte-exact variant used for patches and tree shas), artifact quarantine (`quarantine_untracked`), `ts_print`
  - `ci_config_guard.py` — CI-config write guard (run 35513059821: the adapter "fixed" failing UT by editing a nightly workflow yaml; GitHub rejected the push 6/6 on PAT workflow scope). Whitelist policy (2026-09-21): under `.github/` only `vllm-main-verified.commit` and `vllm-release-tag.commit` may change — everything else (workflows, composite actions, CODEOWNERS, templates) is guarded, deliberately broader than GitHub's own workflow-scope check. Three mechanical layers: brackets every opencode adapter session with a snapshot/restore so a CI-config cheat can't be verified green, strips the dir at both squash chokepoints, and the push preflight aborts loudly on a committed one
  - `detect_commits.py`, `plan_steps.py` — commit detection and planning (impact routing via vllm-report MCP `get_commit_impact_batch`)
  - `commit_ref.py` — replace the pinned verified-commit SHA across tracked vllm-ascend files
  - `baseline_rebase.py` — flow-owned rebase of the accumulated `main2main_baseline` onto upstream main (run #323: the workflow aborted a conflicting rebase silently and planned an 11-day range). Deterministic fast path, then `adapter-rebase` rounds with the conflict + both side diffs; guards: only conflicted files edited, no deletions, no markers, `.py` must parse, `.github/` limited to the two pin files, both pins must keep the baseline's values. Failure aborts the rebase and (strict, CI default) stops the run; non-strict continues fresh
  - `pre_ci_check.py` — per-step: version strings, temp files, format, broken imports (whole-tree module existence under `vllm_ascend/` + symbol checks against BOTH vllm trees: main + pinned release worktree; `MAIN2MAIN_BROKEN_IMPORTS_FULL=0` reverts to diff-only), maintainability, security shapes (added-lines AST scan for the CI CodeQL gate's literal blocking shapes — bind to all interfaces, PR 26608; a shape the same file already carries OUTSIDE the added lines exempts the whole file, mirroring codeql_gate's line-independent `(rule, path)` key, and `# codeql[...]` suppressions are honored — see `security_shapes.py`; `MAIN2MAIN_SECURITY_SHAPES=0` disables); mypy (main 3.10/3.11/3.12 + release 3.10) and CPU-UT are recorded as `skipped`/`deferred` unless `MAIN2MAIN_PRE_CI_STATICS=1`; a missing release worktree emits a skipped `release_lane` entry instead of failing. mypy ignores `[import-untyped]`/`[import-not-found]` for the runtime-only extensions listed in `mypy_env_baseline.json` (`acl`, `hixl`, `vllm_ascend.vllm_ascend_C`) and says so in the detail — a missing `vllm.*` module always blocks (`MAIN2MAIN_MYPY_ENV_BASELINE=0` shows all)
  - `final_quality_gate.py` — push-time gate and, by default, the ONLY mypy/CPU-UT executor: format + mypy (both vllm trees) + `mypy-tests-imports` + `vllm-imports` (whole-tree `from vllm.X` module existence; always runs, even in a reduced round, because an upstream deletion lands on an UNCHANGED ascend file — run 47376794639) + `security-shapes` (added-lines scan for the CI CodeQL gate's literal blocking shapes, PR 26608; always runs even in a reduced round — an adapter fix that introduces one must not learn about it from CI after the push; `MAIN2MAIN_SECURITY_SHAPES=0` disables) + CPU-UT (`ut_check.py`, main batch + release batch with `VLLM_VERSION=<tag>`, known-failure baseline allowlist; fake npu-smi). Parsed `FAILED`/`ERROR` lines are validated against the batch's own target list (`_valid_failure_target`): run 48621545587's main batch carried a caplog line shaped like `FAILED vllm.logger:kv_transfer.py`, it became a "failed node", the next reduced round targeted that non-existent path, pytest collected nothing (exit 4) and the round after fell back to the FULL 28-min batch. Accepts a reduced `scope` (failed checks only, UT narrowed to `failed_nodes`) followed by a mandatory full confirmation round; `harness_error`-only failures stop the fix loop. Fix rounds use a FRESH opencode session (`session_id=""`) and never inherit the run-long session; a `fatal_reason` adapter with an unchanged tree writes `adapter_unavailable` into `quality_gate.json` and stops instead of burning the remaining rounds on the same rejection
  - `ut_namespace.py` — the CPU-UT batch's pytest plugin (`-p main2main_flow.scripts.utils.ut_namespace`): namespace-package shims that keep the ascend tree ahead of vllm's regular `examples/` package on the shared `PYTHONPATH`, plus the `FileHandler` log-dir guard (`MAIN2MAIN_UT_LOG_GUARD=0` disables): a deferred-open handler whose log directory a test deleted gets the directory re-created at open time instead of raising `FileNotFoundError` out of `emit` into an unrelated test (run 48709591650: 148 such nodes on both UT lanes)
  - `release_ut_baseline.json` — CPU-UT node IDs known to fail on the release lane independent of the current adaptation (never block; `MAIN2MAIN_RELEASE_UT_BASELINE=0` shows all). The per-run main-lane snapshot (`base_ut_failures.json`) is now also consulted for the release lane — same node ID **and** the same exception kind the main lane reported in that round (`MAIN2MAIN_UT_RELEASE_INHERIT_MAIN=0` restores the old lane-strict rule) — so this file is for shapes the main lane does not fail at all, e.g. the engram `MagicMock` dtype cases from run 47376794639 and the image-level gaps from run 48621545587 (the release tree's `lmformatenforcer` import and the proxy worker-restart's uvicorn `probe` import). Run 48621545587 is the cautionary tale: those 5 nodes were the ONLY blockers left when the gate's last (budget-exhausting) full pass ran — all 5 main-lane twins had matched the per-run snapshot, so the reduced rounds never saw them
  - `mypy_env_baseline.json` — environment-shaped mypy noise allowlist (module names + the two import codes); consumed by `pre_ci_check._load_mypy_env_baseline` on every lane
  - `run_tests.py` — e2e test runner with two schedulers: `rolling` (default) dispatches a suite the moment enough cards are free and re-dispatches on every completion — no round barrier for idle cards to wait behind; dispatch priority is LPT (more cards, then longer estimate, first), or the caller's order under `preserve_order=True`. `rounds` is the legacy batch scheduler (`MAIN2MAIN_TEST_SCHEDULER=rounds` restores it). Device-overriding tests get an exclusive reserved window (their hardcoded physical 0..N-1); pair alignment still applies
  - `extended_e2e.py` — gate main-e2e case selection: the fixed curated `extended_e2e` policy key (runtime guards against allowlist drift/upstream skip_tests/`_310p` suites/missing files), the `MODE=full` tree-scan resolver (`tests/e2e/pull_request/**/test_*.py` minus `skip_tests`/fixed-set/`_310p`/blocklist), and import-closure tiering + estimated-time ordering
  - `push_to_github.py` — push branch + create PR (non-draft by default; `PR_DRAFT=true` requests a draft; gate-failure retention still passes `draft=True` explicitly) + add labels (`main2main` + `ai-review`) + comment `/review` (initial PR runs AI review first; the patrol later comments `/ci run` only after review has no open findings; `_comment_pr_command` posts the command after `_add_labels` confirms the labels, and a failed comment joins a missing label in the last-step `CalledProcessError` after the baseline write-back); closes old open main2main auto PRs but keeps the newest previous one (highest PR number; draft state is no longer a keep signal) — every older open PR is closed and pointed at the new one, and branch cleanup protects the head branches of all open main2main PRs (query failure skips cleanup). Label application is fail-loud: `_add_labels` returns the failure reason instead of printing a warning, and after the 3 POST attempts it GET-verifies the PR's actual labels (the labeler bot or a human may have added them through another route — the PR's state wins over the POST verdict; an unreadable GET counts as all-missing, silence never reads as success). `push_and_create_pr` raises `CalledProcessError` when a label stays missing — deliberately as the LAST step, after the baseline write-back, so a missing label cannot also lose the accumulated baseline — turning the run red so the unlabelled PR (whose CI never starts: `DEV_SUBMITTER_TOKEN` has pull-requests:write but not the issues write the label POST needs — every auto PR from 24841 to 25909 was labelled by hand days later) is seen the same night instead of after a human notices
  - `ci_log_summary.py` — test log parsing
  - `lessons.py` — submit/persist adaptation lessons to vllm-report
  - `track_pr_ci.py` — PR CI result tracking (vllm-report `daily_refresh.sh` step 10; kept in sync with the vllm-report copy)
  - `pr_ci_monitor.py` — post-push closed loop: polls the PR's check-runs (paginated), classifies failures, and repairs the PR (rebase conflicts deterministically, infra via rerun, content via own-diff triage + adapter-fix).  `classify_log` returns `unknown` for an unreadable/empty log — never `infra` — every read goes through `normalize_log`: it strips ANSI in BOTH spellings (CI runs `pytest --color=yes`, which hid the `FAILED` marker entirely, and a newer gh CLI emits the ESC caret-escaped as the two literal characters `^[` from `gh run view --log` — run 49774384996 printed `^[[1;31m=== FAILED TEST LOGS ===^[[0m` through normalize_log; `_fetch_job_logs` and the fix chain's `_download_job_log` therefore pass `--allow-escape-sequences` to `gh api`, which on an older gh just fails the attempt into the caret-tolerant fallback) **and** the runner's per-line `<job>\t<step>\t<timestamp>` prefix that `gh run view --job <id> --log` adds (cli/cli#13687), which made every line-anchored parser see a job name where `FAILED` should have been; a CodeQL gate log is content, never infra (`_CODEQL_SIGS` — PR 26608: the gate's deterministic finding matched no pytest and no mypy signature, so the failure was "repaired" with a rerun that reproduced it byte-identically; `extract_failure_files` reads only `(new)` finding paths, because pre-existing-on-base files sit outside the diff and would wrongly lean the own-diff triage `inherited`), and `collapse_superseded` keeps only the newest attempt per check name (a cancelled newest attempt falls back to the newest settled one) so a superseded run cannot trigger a rerun or hide the failure it replaced
- `main2main_flow/pr_maintenance/` — standalone maintenance commands for the open `main2main` PRs (driven by vllm-ascend's `/main2main` slash command and its externally dispatched patrol — a `main2main-patrol` `repository_dispatch` event the project's scheduler fires every two hours; installed there tracking this repository's main branch). `python3 -m main2main_flow.pr_maintenance {parse,discover,guard,rebase,resolve-review,fix-scan,fix-apply,fix-writeback}`:
  - `policy.py` — eligibility (`submitter-dev` + `main2main` label + `submitter-dev/vllm-ascend` head), dirty-only conflict rule, recent-push skip, `/main2main` argument grammar, AI-review state-comment parser. Pure, no I/O
  - `github.py` — `gh api` wrapper, discovery (only the newest open submitter-dev `main2main` PR; if it is not conflicting or was pushed recently this patrol round does nothing and older open PRs are not processed), labels, `/ci run` re-arm (a comment: main's `pr_test.yaml` no longer listens to `labeled`), comments, review-thread GraphQL, AI-review findings. `comment`/`reply_to_comment` append the Actions run link to every `/main2main` reply that does not already name this run (`GITHUB_RUN_ID` is a default Actions env variable, so no workflow plumbing is needed; the exact-run-id check keeps write-back's existing "Verification run" line from doubling, and a body referencing a different run still gets this run's link)
  - `patrol.py` — the `main2main-patrol` state machine (deterministic, no LLM): selects the newest open main2main PR, skips busy rounds (pending statuses, active pr_test / ai_review / main2main command runs, recent push) and then decides one slash command in fixed precedence — open AI-review finding → `/pr main2main --resolve-review`; dirty conflict → `/pr main2main --rebase`; failed `ci-basic` / `ci-e2e-main2main` classified via `fix`/`pr_ci_monitor` → `/ci rerun` (all infra), `/pr main2main --fix` (content), `/pr main2main --rebase` (rebase/csrc), no action on unknown; AI review cleared with no main2main CI → `/ci run`. Comments carry hidden `<!-- main2main-patrol head=... action=... -->` markers so the same head+action is never requested twice (`/ci rerun` keyed by failed attempt; new heads after fix/rebase re-arm the action). AI-review state parsing supports both the live compressed summary comment and the legacy orchestrator comment.
  - `remotes.py` — the fork's network URL construction. The self-hosted runners rewrite plain `https://github.com/` git URLs onto an in-cluster mirror (`warning: redirecting to http://git-cdn-service.git-cdn.svc.cluster.local:8000/...`), where git's `gh auth git-credential` helper (it only answers for host `github.com`) yields nothing: a plain-URL read of the **private** fork arrives anonymous and stalls silently until the runner watchdog kills the step (PR 24841 run 47868813518: 18m11s of silence, zero git output), and a plain-URL push dies with `could not read Username` (run 31563761175). `route_urls` is the repo's own proven remedy (`push_to_github._push_via_proxy`, `lessons._resolve_push_targets`): put the PAT **in the URL** — `https://x-access-token:<PAT>@host/...` does not match the `url.<mirror>.insteadOf` prefix, so it reaches the host it names — and return candidates in order: the runner's discovered `insteadOf` mirror base with the token spliced in (it is the one route the runner has already been proven to reach — the same job's public clones take 0.9–2.4 s there), direct github.com, the CI push proxy, then the plain URL. `display_url` masks the token for logging
  - `workspace.py` — fork checkout, branch refs, lease push, commit helpers (git uses the submitter token; `gh` keeps the bot PAT). Every **network** git call goes through `git_net`, which rotates the `remotes.route_urls` candidates, bounds each attempt (`CLONE_TIMEOUT` 600s / `FETCH_TIMEOUT` 300s / `PUSH_TIMEOUT` 900s plus `http.lowSpeedLimit=1024 http.lowSpeedTime=120` so a stalled transfer aborts in ~2 min instead of hanging until the runner watchdog), clears the ambient `actions/checkout` extraheader, and writes `[main2main-pr] <what>: attempt i/N via <masked url>` / `ok ... in Xs` boundary lines to stderr — the previous failure left nothing to diagnose. The clone is `--single-branch --branch <head_ref> --progress` (the fork advertises 600+ branches), and `ls_remote` reads a ref tip with one round trip instead of a full fetch.  A failure the remote itself produced (`non-fast-forward`, `stale info`, `fetch first`, `[remote rejected]`, `failed to push some refs`) is raised on the spot instead of being retried on the next route — no other host changes that verdict, and retrying buries the lease/protection reason under "every route failed"
  - `rebase.py` — calls `scripts/utils/baseline_rebase.rebase_baseline(strict=True, allow_ai=True)`; a `use_fresh` outcome is rolled back and reported instead of ever replacing the PR branch. The ruff gate runs before the push: auto-fixed style rides in as a `style:` commit, and a real error that survives the auto-fix gets ONE bounded gate-retry round with the ruff output in the prompt (`agent.build_rebase_retry_prompt`; the fix/review chains' `gate_retry` convention) before it stops the push — PR 26608's shape: git auto-merged the same adaptation twice (once from the branch, once from main, worded just differently enough that both hunks survived), the duplicate keyword arguments only surfaced at this gate, and without a retry round no agent was left to delete one copy. The retry round is a new agent touch outside baseline_rebase's own `.github` guard, so it is bracketed with `ci_config_guard` (CI-config edits are discarded and the round refused) and its transcript lands in `/tmp/main2main-rebase/agent-trace-retry.jsonl`. `pre_rebase` is the push-free, comment-free variant shared by the fix and resolve-review chains: fetch upstream, rebase the checked-out workspace branch onto main via the same `rebase_pr_branch` (adapter-resolved conflicts included), and report `ok/mode/base_sha/moved` — it never touches the remote PR head, so every caller's lease stays valid
  - `review.py` — agent round over open AI-review findings + unresolved human threads; pre-rebases onto current main BEFORE the no-findings check, so a conflict-only request can push a rebase-only head too; the branch is pre-rebased onto current main (`rebase.pre_rebase`, `MAIN2MAIN_REVIEW_PRE_REBASE=0` restores the old no-rebase behavior) BEFORE the agent runs — the re-armed CI rebases onto a main snapshot, so a stale branch fails CI no matter how good the fixes are, and the CI snapshot is taken AFTER the rebase so main-side `.github/` changes are the baseline rather than "agent CI edits"; an unresolvable pre-rebase stops with a `--rebase` pointer instead of burning the agent round. CI config is snapshotted with `ci_config_guard` and reverted after the run (code edits kept); nothing is pushed without a code change and a fresh lease — except a rebase-only head: when the agent changes nothing but the pre-rebase moved the branch, the rebased head is pushed and a comment says so (PR 25909 sat unfixed for half a day because a needed rebase was only ever a comment away) — while the PR-25072 hardening still refuses to push a resolution that claims `fixed` items over a clean tree; a new head requests AI review validation with a `/review` comment (adding the `ai-review` label first if needed) but does NOT comment `/ci run` (the patrol requests CI only after the re-review has no open findings). The ruff gate runs before the push: auto-fixes ride in the agent commit, and a real error that survives gets ONE bounded gate-retry round with the ruff output in the prompt (the fix chain's `gate_retry` convention; `MAIN2MAIN_REVIEW_GATE_RETRY=0` restores single-shot, and the retry's transcript lands in `agent-trace-retry.jsonl`) before it stops the push — two PR 25714 rounds failed byte-identically on a SIM105 whose auto-fix ruff itself marks unsafe, so a blind re-run buys nothing. Per-item statuses are matched by finding `id` / human `thread_id` with a comment-id fallback, and a report that matches none of the requested ids (or is missing entirely) is reported on stderr and in the `/review` comment while every item stays on the safe `needs-discussion` default (no thread resolved) — PR 27819 posted "Addressed all four human review threads" while all four replies defaulted to `needs-discussion` because the agent's item ids did not match the thread ids. Since PR 25072 (the agent's summary claimed "Applied three targeted fixes" over an unchanged tree and the round exited 0 as a benign no-op) the resolve-review round carries the same hardening as the fix chain: the prompt names the absolute workspace and forbids agent commits, the entry HEAD is `reset --soft` back over a self-made commit, the transcript is persisted as `agent-trace.jsonl` next to `resolution.json`, and a clean tree writes `no-changes.md` — when `resolution.json` marks items `fixed` that are not in the tree the round fails non-zero instead of commenting "no code changes" over the agent's claim to the contrary
  - `fix.py` — the `/main2main --fix` chain stages (scan/apply/write-back, wired into vllm-ascend's `_main2main_pr_job.yaml` as mode `fix`): scan collects the failing check-runs of the PR head (round 1) or the previous round's verification run (round 2, identified via check-run `details_url` run ids) plus their job logs and `selected-test-logs-*` artifacts, classifies them with the `pr_ci_monitor` signatures. When the current head has no CI suite status at all yet (e.g. `--resolve-review` pushed a new head without re-arming CI — PR 27819 had a `ci-e2e-main2main` failure on `9f564a1` and a fresh head `0356571` with only `ai-review` pending), scan probes once, sees no `ci-*` status, and falls back to the PR's latest `ci-gate` failure report comment (`<!-- vllm-ascend-ci-gate-report -->`: its commit sha + failing suite run links, expanding the short sha via the commits API or the failed run's `ci-gate-result-*` artifact) so the failed jobs of that run are the evidence while `head_sha` (apply base and write-back lease) stays the current head; only failed jobs in the fixable families are accepted (`pre-commit`, `unit-test`/`cpu-ut`, `end-to-end-test`/`end-to-end-test-upstream`), and a report whose failure is gate-level (no failed suite — approvals/labels/title) or carries only other jobs (`codeql`, `prepare`, `select-tests`, csrc cache, suite publisher) is skipped, walking previous PR head SHAs from the bot's `/ci run` accepted comments (`**Commit**: <sha>`, newest first, max 5) and checking each head's `ci-*` failure statuses for a fixable failed job (`evidence_source=previous_ci_run`) before giving up; `scan.json` records `evidence_head_sha`/`evidence_source`/`evidence_run_ids`/`evidence_suites`, the comment names both heads, and `build_fix_prompt` warns the agent to re-check against the current tree and not revert intervening fixes. A pending `ci-*` status on the current head still uses the old wait path, and a settled verdict (green or failures) never falls back. Rebase/csrc signatures → report + `--rebase` pointer, infra → report only) and writes the digest to `/tmp/main2main-fix` (the digest opens with a per-lane grouping of the failed targets, and the scan document carries a machine-readable `checks` list — name, `vllm_ref`, targets — for the apply stage's coverage check; pytest collection errors are targets too: `_extract_failed_targets` reads `ERROR tests/...` lines — a nodeless one has no case granularity, so the whole FILE becomes the target, because its tests never ran and a fix that repairs the import must re-run all of them. PR 25714: 17 files died at import (23 ERROR lines, zero FAILED lines of their own), the scan routed nothing for them, the fix restored their imports, and 7 previously-unrun tests went red only in the pushed head's full batch while the round reported "verified"; the cpu-ut batch's `pytest -n 8 -q -rs` narrows the short summary to SKIPPED and prints NO `ERROR` line at all (run 49774384996 / PR 26556: one import error failed the whole 897-target batch, `27908 passed ... 1 error`, and the scan read 0 targets), so pytest's ERRORS section header `____ ERROR collecting tests/... ____` — the only per-file trace such a log carries — routes the file too; a NEW CodeQL gate finding routes its `tests/` file the same way (`_CODEQL_FINDING_RE`, PR 26608: the gate's log matched no pytest/mypy signature so the failure read as infra and a rerun reproduced the deterministic finding byte-identically — only `(new)` findings block, pre-existing-on-base ones never route a target, and the finding's test file is the round's verification); apply pre-rebases the workspace onto current main FIRST (`rebase.pre_rebase`, `MAIN2MAIN_FIX_PRE_REBASE=0` restores the old behavior) — the verify legs rebase the published branch onto a main snapshot (`base_sha` from `fetch_upstream` at publish time), so a stale branch is a guaranteed late failure past every agent round (PR 25909: round 1's agent fixed 85 targets, all 6 verify legs then died at "Rebase on main snapshot" one hour after upstream #24887 landed in the same file, and the round-2 scan routed the whole chain to a manual `--rebase` nobody ran); an unresolvable pre-rebase stops the chain with a `--rebase` pointer instead of burning the agent round, and nothing is pushed by the pre-rebase itself — the PR head only moves at write-back. The apply stage's **stdout is a JSON contract** (`_main2main_pr_job.yaml` captures it into `$RESULT` and reads every field with jq), so `apply_stage` mirrors the whole implementation's stdout to stderr and prints only the final JSON document — run 49248150745 (PR 25909, the day the pre-rebase landed): `baseline_rebase`'s `ts_print` chatter went to stdout ahead of the document, jq's parse then failed inside `$(...)` in an `echo` (a failure `set -euo pipefail` never sees, because the echo itself succeeds), every output read as the empty string, the verify job skipped on `has-targets == ''` and the write-back cloned `--branch ""` ("Could not find remote branch  to clone" — note the double space, an empty branch name, on every route); `pre_rebase` itself now redirects the rebase chatter to stderr, and the write-back refuses an empty verify branch before touching the remote instead of pushing a tree whose verification was silently skipped. Then one agent round runs over the evidence (CI config snapshotted/restored, ruff + the repo's pre-commit hooks verified locally, no push of the PR head — and the ruff lint gate rides the same ONE bounded gate-retry ladder as pre-commit/mypy with `gate_kind="ruff"`: PR 26608's pre-rebase auto-merged the same adaptation onto both sides worded differently, the duplicate keyword arguments surfaced at the ruff gate, and the old fail-fast path burned the round's agent work with no retry left to delete one copy; the retry prompt carries the delete-ONE-copy duplicate rule for ruff/pre-commit kinds only, and the whole ladder re-runs from ruff after the retry), then ONE bounded coverage retry (`MAIN2MAIN_FIX_COVERAGE_CHECK=0` disables) when the agent's `fix-summary.json` `items` do not account for every failing check — a summary without `items` degrades to matching check names/targets against `targets_fixed`/`summary` (PR 25714: round 1 fixed only the main-lane `encoder_decoder` contract while both release-lane legs failed the identical verification, and a full extra round was spent on what one more focused agent pass covers; the retry transcript lands in `agent-trace-r{n}-coverage.jsonl`, and verification stays the final judge) — then publishes the tree to the fork's `main2main/fix/{pr}/r{round}` branch and routes the failed targets through the repo's own `select_tests.py`; write-back pushes the verified branch onto the PR head (`--force-with-lease` against the scan-time head, `skipped` verification counts as green for pre-commit-only fixes), republishes the fork baseline and re-arms CI (`/ci run` comment), or dispatches exactly one retry round (round 2 continues from round 1's branch, context flows through git history; the dispatch payload uses the `source-run-id` input name exactly).  Scan rules learned from PR 24841 (job log unreadable → "every failing check looks environmental", nothing fetched, no evidence left): only the newest attempt per check name is examined (superseded runs are `cancelled`, their logs are gone) and a cancelled-only name is reported as "not a green verdict"; the `selected-test-logs-*` bundle is downloaded for EVERY failing run **before** any verdict, into `artifacts/run-<id>/<name>/` (the artifact name repeats across runs), its text is attached to the record unconditionally (it is the clean pytest log, so target parsing must see it even when the job log was classified `content`) and it re-classifies `infra`/`unknown` records (`log_source=artifact`); an unreadable log is `unknown` and makes `fix-scan` exit non-zero instead of reporting a no-op; `scan.json` + `summary.md` (per-job `name/run_id/job_id/conclusion/classification/source/bytes/targets/artifact_logs/fetch_error`, plus `superseded`/`cancelled`) are written on every outcome, including `has_fixables=false`; a content test job that yields zero targets prints the FAILED-bearing lines to stderr (a refusal never uploads the evidence, so the job log is the only diagnostic channel); and a content failure of a NON-test job with neither targets nor pre-commit findings is refused (nothing in the chain could verify a fix for it), with a comment that names the evidence actually read and does not promise an artifact. A content test job with no parsable pytest target is no longer refused at scan time: the old refusal repeated with every log layout the parser had not seen (the `-q -rs` FAILURES-section of PR 26608 — `-rs` narrows the short summary to SKIPPED, so the only per-test trace is the `____ test_name[param] ____` header, which matches no signature), so the blind check is flagged `needs_target_extraction` in `scan.json` and the refusal moves to the apply stage's **agent target extraction** (`_merge_agent_targets`, `MAIN2MAIN_FIX_AGENT_TARGETS=0` restores the scan-time refusal): the fix prompt asks the agent to read the blind check's raw log and report the failed node ids itself as `check_targets` in `fix-summary.json` (an agent reads prose far better than a signature list and needs no patch for the NEXT unseen shape), a check whose log shows only runner/container errors (`execCpToPod`, "Executing the custom container implementation failed") gets disposition `infra` and is reported/rerun instead of fixed, every reported target is validated deterministically against the worktree (`tests/**` node shape + the file must exist, so a hallucinated id cannot steer the verification), the merge runs BEFORE the gates so a gate retry cannot lose it from a rewritten summary, a flat `targets`/`targets_fixed` list is the fallback and joins EVERY version bucket (the same conservative rule an unresolvable vllm ref gets), and a blind check the agent can neither resolve nor disposition as infra refuses the round there — the exact "unverified push" shape PR 24841's scan-time refusal guarded against, now with `agent-analysis.json` (per-check targets/dropped/infra/unresolved) as evidence.  Apply-side diagnosability (PR 24841: the agent's summary described the correct fix and the worktree was still clean, so the round reported "no code changes" with nothing to inspect — `run_agent` captures the transcript and the workflow captures the stage's stdout): the apply stage remembers the entry HEAD and `reset --soft`s it back over a commit the agent made itself (models ignore the "do not commit" rule, and a clean tree reads as a no-op), persists the JSONL transcript as `agent-trace-r{round}.jsonl` (headers included, 2 MB head/tail cap; a pre-commit-gate retry gets its own `-retry` file), and on a genuinely unchanged tree writes `no-changes.md` next to the evidence (`git status --porcelain -uall`, `log --oneline -5`, `reflog -10`, `stash list`, the commit count since entry, the status of the workflow's own `/__w/vllm-ascend/vllm-ascend` checkout, and the transcript tail) before commenting — an agent commit, a failed tool call and an edit in the wrong checkout each look different there. `build_fix_prompt` now names the absolute workspace path and tells the agent to self-check with `git -C <workspace> status --porcelain`.  Two guards learned from PR 25740 (the fix chain ping-ponged because each verification axis was only visible in CI): (1) a **local mypy gate** (`verify_mypy`, `MAIN2MAIN_FIX_MYPY_GATE=0` disables) runs after the pre-commit gate over the fix's changed python files under `vllm_ascend/`/`examples/`/`tests/` — the repo's pre-commit hooks NEVER run mypy (it is a separate step of the CI pre-commit job, which checks the vllm tree out at the verified main commit onto PYTHONPATH and runs `tools/mypy.sh`'s `mypy --follow-imports skip --check-untyped-defs`), so an agent's ruff-green fix could still be CI-red: the gate fetches the vllm source at `_read_pin` (git fetch first — the runners' insteadOf mirror is the proven route — codeload tarball fallback, memoised per pin under the tempdir), runs the same mypy flags over the changed files, feeds findings through the same ONE bounded gate-retry (the retry prompt names which gate rejected the tree) and blocks the push when they survive; fail-open on tooling/environment errors (mypy uninstallable, source unfetchable, mypy crash — CI mypy stays the gate). The fix prompt now also carries the durable shapes (`# type: ignore[attr-defined]` / `module.__dict__["X"] = module.Y`) plus a NEVER-delete-a-compat-shim rule — the PR 25740 agent deleted a HiSparse rename shim to silence `[attr-defined]` in one round and restored it byte-identically in the next, ping-ponging CI for a full day; (2) a **runtime guard** for target-less rounds (`MAIN2MAIN_FIX_RUNTIME_GUARD=0` disables): a scan with no test targets routes no verification and "skipped counts as green" then ships runtime edits untested — exactly how the shim deletion broke cpu-ut (67 failed + 23 collection errors) — so the apply stage token-compares every runtime-slice file against HEAD (`_code_tokens` strips comments and blank lines, so the sanctioned `# type: ignore` shape passes); docstring edits count as semantic (conservative), and the prompt warns a target-less round to stay comment-level before the guard has to refuse it. A third guard, the **guard set** (`_guard_set_targets`, `MAIN2MAIN_FIX_GUARD_SET=0` disables), closes the PR 25714 verification blind spot: the failed-target set only proves what CI already ran red, so the 7 previously-green tests asserting the values the restored shim now maps differently (`.hisparse_resident` vs `.hisparse_device`) went red only in the pushed head's FULL cpu-ut batch while the round reported "verified" — the apply stage now computes, from the fix's semantic runtime changes, every `tests/ut/**/test_*.py` importing a changed `vllm_ascend` module (dotted module name, short-name `from vllm_ascend import x` import, and submodule references through a changed package `__init__`; the root `vllm_ascend/__init__.py` is skipped — it matches every test and only a full batch verifies it), drops files that already carry a failed target, caps the set at 12 files ranked most-related-first (path-name overlap with the module, so a broad import cannot crowd the directly affected files out; the cap is announced on stderr) and merges the survivors into EVERY `verify_matrix` version leg with the list persisted as `guard-set.txt` — a source-code fix is therefore verified against its related UTs before any push, a red guard file fails the verification like any other target (round 2 then parses it from the verify log as an ordinary failed target and the agent updates the assertion), and the coverage-retry prompt names the concrete list so the agent can update stale expectations in the same round. The runtime guard co-operates: a target-less round with semantic runtime changes is REFUSED only when the guard set is empty (no UT imports the changed modules — nothing in the chain could verify the change); a non-empty guard set turns it into a verifiable round whose legs run the importing tests.  Routing (`_route_targets`) calls vllm-ascend's own `select_tests.py`, whose output contract is "write `test_groups=...` to `$GITHUB_OUTPUT` when that variable is set, print to stdout otherwise" — inside an Actions step it is always set, so the child gets a copy of the environment with `GITHUB_OUTPUT` removed (round 1 of PR 24841 died as "select_tests.py printed no test_groups output" after the agent had already fixed the tree); the no-output error carries the script's stdout/stderr tail.  The returned groups are then collapsed to ONE group per card-type family, onto the family's largest runner (`_collapse_groups`, `MAIN2MAIN_FIX_COLLAPSE_GROUPS=0` restores the fan-out): `select_tests.py`'s `partition: count` buckets are full-PR-CI parallelism (`a2-1: count 7`, `a3-2: count 5`), which turned PR 24841's 15 failed targets into 24 verify jobs (7 a2-1 + 5 a3-2 buckets × the two vLLM versions the failures were seen on) — the fix round runs the identical node-id set serially on one runner per card family instead.  The family key is the partition name minus its trailing card count (`a3-2` → `a3`), so future labels (`a3-8`, `a5-2/4/8`, …) fold with no registration while distinct machine classes (`a3-800i` vs `a3-800t`) never cross-merge; a family arriving as a single group keeps its own runner (a lone `a3-2` set does not occupy a scarcer 4-card machine).  Folding across card counts is safe because `run_selected_tests.sh` reads `num_npus` only for log/cache naming (each target drives its own world size) and one family's labels share image tag and csrc cache target.  The routing is also **per vLLM version**: the scan attributes every failed target to the version it failed on (`version_targets`; a record whose version could not be resolved conservatively joins every version), and `_route_for_verification` routes each version's list separately — each with its own `failed-targets-<version>.txt` evidence file — and emits a `verify_matrix` of `{vllm_version, test_groups}` legs the workflow fans out on, so a skewed failure split (a2-1 + a3-2 red on main, one a2-1 red on the release lane) verifies three (target, version) legs instead of the cross product's four (`MAIN2MAIN_FIX_SCOPED_VERSIONS=0` restores the cross product; a partial or absent map falls back to it).  The legacy `test_groups` output stays the collapsed union over all versions, so the pre-matrix workflow yaml behaves exactly as before the matrix PR.  Every comment-and-stop branch in apply/write-back goes through `_fail` (`rebase.py`/`review.py` print their own), which also prints `[main2main-pr] <reason>` to stderr — the workflow captures the stage's stdout (`RESULT=$(python3 -m ...)`), so a failure reported only through the PR comment leaves the job log silent (that is what made this round need inference)
  - `lint_guard.py` — the shared ruff gate: pins the repo's `ruff-pre-commit` rev, installs that exact version, runs `ruff check --fix` + `ruff format` then re-checks; fail-open on tooling errors (no config / ruff uninstallable), fail-closed when real errors survive the auto-fix
  - `baseline_sync.py` — after a successful rebase/review/fix push, republishes the branch to the fork's `main2main_baseline` (`--force-with-lease` against the SHA just fetched) so the next daily run inherits the fix; the write only happens when the branch's vLLM level (parsed from the `main2main: sync vllm upstream (old...new)` marker) is at or ahead of the baseline's — equal levels write directly, otherwise the vLLM compare API decides — so an in-flight job from an older PR cannot roll the baseline back; failures are logged, never fatal
  - env contract: `GH_TOKEN`, `MAIN2MAIN_PUSH_TOKEN`, `MAIN2MAIN_MODEL`, `MAIN2MAIN_GIT_NAME`, `MAIN2MAIN_GIT_EMAIL`; tests in `main2main_flow/tests/test_pr_maintenance_*.py`

## workspace/ is volatile

`initialize` **deletes and recreates** `workspace/` on every run. Never put anything there you want to keep. All step artifacts (`workspace/steps/<step-id>/upstream.patch`, `step_summary.md`, `step_target.patch`, `opencode.log`, `opencode_raw.jsonl`, `tests/round-*-result.json`, `pre_ci_check.json`, `pre_ci-round-<n>.json`, `tree-events.md`, `format-autofix.md`) live under it. Filenames are centralised as constants in `scripts/utils/utils.py` — reuse them, don't hardcode strings.

## State & path constants

- `WORKSPACE_DIR = <repo>/workspace` (computed from `__file__`, respects `MAIN2MAIN_WORKSPACE` env var).
- Path resolution priority in `initialize`: CLI arg → env var (`VLLM_PATH`, `VLLM_ASCEND_PATH`, `VLLM_TARGET_COMMIT`) → default. URLs starting with `http(s)://` or `git@` are auto-cloned; existing target dirs get **removed first**.
- `initialize` records `original_vllm_ref` / `original_ascend_ref` and `generate_final_post` checks them back out (`-f` for ascend). If you add new checkouts/branch switches mid-flow, make sure restoration still works. `original_ascend_ref` is computed **after** the baseline rebase (`baseline_rebase.py`) — see "Baseline rebase (flow-owned)".

## Retry & test loop semantics

`process_steps`: per step, run `_ai_analysis` then `_run_e2e_test`. Pass → next step, reset `retry_count`. Fail → `retry_count++` and re-enter `_ai_analysis` in fix mode. At `retry_count >= _MAX_E2E_ROUNDS` (5) the step is reverted and the run ships as `UpgradePartial` (0 completed steps ⇒ no PR at all). Two skips:
- adapter-declared **no-op** steps (`is_noop`, first attempt only) skip the per-step e2e and just commit the verified.commit bump
- a **0-step run** (`current_step == 0` after process_steps) skips PR creation entirely

Fix rounds are **reduced**: `retry_count > 0` re-runs only the cases the
previous round failed (node IDs from the per-suite summaries; whole suites
when the failure has no case granularity — collection crash, timeout kill).
The first round is always the full allowlist.  A green reduced round is
confirmed against the full allowlist on the same tree before the step may
commit (`MAIN2MAIN_E2E_CONFIRM_FULL=0` opts out) — that is what makes the
5-round budget affordable: a reduced round is ~3 min for one suite vs ~25
min for the full set on a 16-card pool (run 41014231793 spent 24 min per
round on a single failing suite).

The e2e **stop-loss** compares the failing set at case granularity (suites
+ failed node IDs) and abandons the step after
`MAIN2MAIN_E2E_STOPLOSS_ROUNDS` consecutive identical rounds (default 3, so
the adapter gets two fix rounds on an unchanged picture; `2` restores the
pre-2026-10-30 rule).  Case-level matters: the old suite-level rule could
not tell "same file, same assertion" (no progress) from "same file,
different cases" (progress) — run 41014231793's step-1 died after one real
fix attempt on a single-suite blocker.

Inside `_ai_analysis`, the attempt loop (up to 3×):
1. **adapter** (role=adapter) — generates adaptations, consults vllm-report via MCP
2. `run_check` — per-step pre-CI: version_strings, temp_files, broken_imports, format, maintainability. mypy + CPU-UT are **deferred to the final quality gate** (`MAIN2MAIN_PRE_CI_STATICS=0`, default since 2026-12-03) and recorded as `skipped` with `deferred: true`; `=1` restores the per-attempt statics
3. **adapter-qa** — independent AI review (separate opencode session, no generator context)
4. All pass → break. Any fail → retry with **adapter-fix** (role=adapter-fix, with error_logs inlined).

A per-step adapter `fatal_reason` with an UNCHANGED tree sha fails the
step immediately (`self.state.test_errors = ["adapter unavailable ..."]`)
instead of flowing into the `is_noop` path.  The guard compares the tree
sha before/after the call rather than `modified_files`, because that list
is the CUMULATIVE diff vs HEAD — after an earlier step it is non-empty
even when this attempt wrote nothing.  Without the guard, a dead session
launders into an 18-no-op-step run whose real break (the deleted
`minimax_linear_attn` import) is never seen (run 47376794639).

**Why the statics moved** (run 47029546736: 0/4 steps, no PR): every
attempt paid a full 27k-test CPU batch plus three mypy versions
(~10-12 min), and the run's 19 attempts spent ~3.5 h of CPU for 21.7 min
of real e2e — the gate would have proven the same thing once.  Deferring
does NOT weaken certification: the gate still runs format + mypy (both
trees) + CPU-UT (both lanes) on the cumulative diff, and a red gate still
blocks the push.  Two knobs keep it honest: `MAIN2MAIN_PRE_CI_STATICS=1`
restores per-step statics when bisecting which step broke a type
contract, and the gate warns when it is the only executor while
`MAIN2MAIN_UT_GATE=0` disables UT there too (then UT runs nowhere).

**Tree durability** (run 46925603949: 0/4 steps, no PR): `format.sh ci`
runs pre-commit `--fix` hooks BEFORE mypy, so a GREEN `format` check can
still have rewritten the adapter's own hunks — mypy/UT then verify a tree
the adapter never produced.  The tell was ruff `B010` rewriting
`setattr(mod, "OpaqueBase", X)` back to `mod.OpaqueBase = X` on all 5
attempts (same two `[attr-defined]` errors each round).  `_ai_analysis`
now diffs the tree sha before/after `run_check` and records
`check-rewrite` events plus A→B→A `tree-rollback` events (a repeated sha
that is NOT the previous attempt's), writes `tree-events.md` +
`format-before.patch`/`format-after.patch`/`format-autofix.md` into the
step dir, attaches them to the failing attempt's `error_logs`, and the
exhausted lesson names a rewrite as "not a contract gap" instead of
telling the next run to "reuse the shrinking trajectory".  The durable
shapes (`obj.__dict__["CONST"] = value`, `ModuleType` + `__dict__`, a
`vllm_version_is` branch) are documented in `common-pitfalls.md` and
`adapter/SKILL.md`.

Every e2e run (per-step, gate, release smoke) uses the same ROLLING
scheduler by default (2026-09-16): a suite launches the moment enough
cards are free and the next fitting suite starts as soon as devices are
released — idle cards never wait behind the slowest suite of a batch
(run 34994732545's gate e2e: five barrier rounds turned ~20 min of
device-time into 42 min of wall).  `MAIN2MAIN_TEST_SCHEDULER=rounds`
restores the batch scheduler.

The same checks run ONCE at push time in the final quality gate
(`final_quality_gate.py`) on the CUMULATIVE diff, fixing failures via
adapter-fix (max 5 rounds) and re-running e2e to confirm no regression.
Because the per-step statics are deferred, this gate is the only place
mypy/UT execute — so a failed round hands the adapter the failing check's
full log (`ut_gate.log`) alongside `quality_gate.json`, and the next round
is REDUCED: only the checks that failed re-run, UT only the node IDs it
failed (`failed_scope_from`).  A green reduced round is never the final
word: it is confirmed by one full certification pass on the same tree
(`MAIN2MAIN_GATE_CONFIRM_FULL=0` opts out).  A failure whose checks all
report `harness_error` (unreadable mypy target, broken environment) stops
the loop instead of buying 5 adapter rounds.
The gate's UT runs TWO batches: main tree, plus the pinned release worktree
with `VLLM_VERSION=<tag>` (release-lane failures matching
`release_ut_baseline.json` never block); a reduced round only re-runs the
release batch when the release lane produced the failure.
`MAIN2MAIN_UT_GATE=0` disables UT in the gate.

**Gate-failure retention** (run 50227678329: 3/3 steps adapted, gate UT
port-collision failures exhausted 5 fix rounds and the run returned before
push, losing 130 commits): every failed gate records
`quality_gate/gate_status.json` (`kind`: `static` / `e2e` / `smoke`, detail,
failed checks/UT nodes, error logs).  Instead of returning with no PR:
- `static` failure (format/mypy/UT/imports/security, including a gate-e2e
  `static_failed` verdict) creates a **draft PR** via
  `push_and_create_pr(..., draft=True, update_baseline=False)` with the usual
  `main2main` labels so `/main2main --fix` can repair and verify it;
- `e2e` and `smoke` failures push only a `main2main_auto_<timestamp>` **backup
  branch** (`push_backup_branch` replays the cumulative
  `final_target.patch` onto the restored baseline — no PR, per the 2026-10-15
  red-e2e-does-not-ship rule);
- no path updates `main2main_baseline`; `final_status` stays failed.
`generate_final_post` captures the cumulative working-tree diff (including
uncommitted gate fixes) into `final_target.patch` on a failed gate before its
final checkout restores the baseline.  Switches:
`MAIN2MAIN_GATE_FAILURE_PR=0` falls back to branch-only backup,
`MAIN2MAIN_GATE_FAILURE_BACKUP=0` disables branch preservation.
The release batch grades the release tree against the SAME venv the main
batch uses, so a dependency only the release tree declares reads as a
`ModuleNotFoundError` and burns fix rounds on an environment defect (run
48621545587: three structured-output nodes blocked on `lmformatenforcer`,
declared as `lm-format-enforcer == 0.11.3` in v0.34.0's
`requirements/common.txt`).  `check_ut` therefore installs the release tree's
`requirements/common.txt` entries the venv LACKS — once, before the fan-out
(`_install_missing_release_requirements`).  The venv is
`--system-site-packages` and shared with the main batch, so the defaults are
narrow on purpose: absent-only (`MAIN2MAIN_UT_RELEASE_INSTALL=versions` also
reconciles versions, but never a downgrade and never a shared runtime pin —
`torch*`, `numpy`, `transformers`, `compressed-tensors`, `xgrammar`,
`setuptools`, … — because the release tree's pins are OLDER than main's and a
venv-local install shadows the image for both lanes; `=0` disables), an
unreadable distribution probe installs NOTHING (fail closed, never
"everything is missing"), name lookups are canonicalized (`outlines_core` vs
`outlines-core` used to re-pip four satisfied packages every round), and the
outcome lands in the UT `detail` plus `quality_gate.json`
(`checks[ut].release_install`) instead of surfacing as a bare import error.
Node-exact `release_ut_baseline.json` entries stay necessary for failures no
requirement can fix — the proxy `Could not import module "probe"` cases are a
spawn-path problem, not a missing wheel.

Run 48709591650 is why the release lane now also reads the per-run snapshot:
4/4 steps adapted and 116 commits shipped to the working tree, then the gate
lost the PR on 152 "new" release-lane failures whose node IDs were ALL in
`base_ut_failures.json` (148 `FileNotFoundError` + 4 nodeless collection
errors).  The cause was the log-handler class, not the adaptation: a
`FileHandler(delay=True)` points at a test's `tempfile.mkdtemp` log dir, the
test deletes it, and the next test that logs raises from `_open` (it is not
routed through `handleError`), so whichever node logs first dies.  The main
lane's copies matched the snapshot; the release lane's were "new" because
`_node_matches_baseline` only ran for main-lane tokens, and the gate burned
all 5 fix rounds rewriting 19 `tests/ut/**` files (the first rounds were a
different trap: `MAIN2MAIN_UT_LANES_PARALLEL=1` put both lanes in one network
namespace, so the proxy suite's fixed ports — 19001/19002/19080, `_kill_port`
shells out to an absent `netstat`, `tcp://*:5557` — collided).  Two guards
now exist: the release lane exempts a node the snapshot already fails on the
main lane **while both lanes report the same exception kind**
(`MAIN2MAIN_UT_RELEASE_INHERIT_MAIN=0` restores the lane-strict rule, so a
release-only `TypeError`/`AttributeError` on an env-broken node still
blocks), and the `ut_namespace` pytest plugin re-creates a deleted
`FileHandler` log directory at open time (`MAIN2MAIN_UT_LOG_GUARD=0`).
Note that a reduced round cannot stand in here: those 152 passed when the
same nodes were re-run alone (192-node reduced batch) and only fail in the
full 29.5k collection, which is exactly what the post-reduced confirmation
pass runs.

Two things make a full gate round affordable (run 48621545587 spent 3h48m
in the gate, 28 min of it per full UT pass, with every NPU idle):

* **the four read-only statics run concurrently** after `format` (which
  must stay first: its `--fix` hooks rewrite the tree every other check
  grades).  mypy, `mypy-tests-imports`, `vllm-imports` and UT only read the
  tree and wait on subprocesses, so a round costs `max(mypy, ut)` instead
  of the sum.  Both mypy passes use `fresh_cache=True` (`--no-incremental`)
  and therefore share no cache dir; the only shared state is the persistent
  lint venv, which `_ensure_mypy_venv` now serializes behind a module lock
  and the gate pre-warms before the fan-out.
  `MAIN2MAIN_GATE_PARALLEL_STATICS=0` restores the serial order.
* **UT shards + parallel lanes**.  A lane is ~29.8k tests at a uniform
  ~27.6 ms/test (822.85 s main + 839.26 s release), so `MAIN2MAIN_UT_SHARDS=N`
  splits it into N **contiguous** chunks of the collection-ordered file
  list (round-robin would move a module-level polluter ahead of its victims
  in another process), each job keeps its OWN `target_files` provenance set,
  and the per-job log parts are spliced in `(lane, shard)` order so the
  transcript never depends on completion order.  `MAIN2MAIN_UT_SHARDS`
  defaults to 1 (raise it after the equivalence run: same tree, 1 vs N,
  compare `failed_nodes`); the main and release lanes overlap by default
  (`MAIN2MAIN_UT_LANES_PARALLEL=0` serializes them).  A timed-out shard is
  now a blocking violation — it used to append only a detail line and leave
  `violations` empty, so a hung batch read as green.
  Parallel lanes still share the host's fixed ports and `/tmp` RPC paths
  (disaggregated-prefill proxy examples bind 19001/19002/19080 and
  19101/19102/19181; `test_request_lifecycle.py` uses `/tmp`): run
  50108541407 lost its PR when a reduced round re-ran proxy-heavy nodes on
  both lanes at once (`Address already in use`, 502/503, no PR).  The gate
  now stays **parallel-first** (a green full pass pays nothing extra) and on
  a parallel UT failure re-runs the union of both lanes' `blocking_nodes`
  serially (`lanes_parallel=False`) into its own transcript
  (`ut_gate_serial_confirm.log`), treating failures that no longer reproduce
  as cross-lane environment collisions; reduced rounds run serially from the
  start.  `MAIN2MAIN_UT_SERIAL_CONFIRM=0` restores the strict single-pass
  verdict; timeout/collection-crash failures (no node granularity) are never
  auto-cleared.

The gate also runs `vllm-imports` on EVERY round (reduced included): a
whole-tree existence scan of every `from vllm.X` import under
`vllm_ascend/`.  It exists because the diff-only per-step check cannot see
an upstream module deletion that lands on an UNCHANGED ascend file — run
47376794639's target vllm commit removed
`vllm.model_executor.layers.mamba.linear.minimax_linear_attn` while
`vllm_ascend/ops/bailing_moe_linear_attn.py` still imported it; 18 no-op
steps each verified "no diff to check" and the break only surfaced as a
CPU-UT collection crash inside this gate.  Scan-only entries never inject
a diff into an unchanged file (no auto-fix, no release-symbol audit), and
the kickoff `base_broken_imports.json` snapshot exempts pre-existing ones.

Gate fix rounds always open a FRESH opencode session (`session_id=""`):
the run-long session is what 400'd 24 times in run 47376794639, and a
gate round costs ~15-19 min of reduced statics, so reusing history is
never worth it.  When the adapter reports `fatal_reason` (context limit /
non-retryable API rejection) AND the tree sha did not move, the gate
writes `adapter_unavailable` into `quality_gate.json` and stops
immediately — the remaining rounds would buy the same rejection, not a
fix.  An adapter that edited files BEFORE the rejection still counts as a
real round and is re-verified normally.

After the main-lane e2e is green, the gate also runs a release-tag e2e
SMOKE (8 nodes from `test_policy.json` `release_smoke`, ~12min): run_tests
with `skip_setup=True` and PYTHONPATH pointing at the release worktree +
`VLLM_VERSION=<tag>` — the only check that executes the release lane's
engine lifecycle (the PR-CI release e2e leg is main2main-label-gated, so
flow PRs are the only per-PR executors).  A lane probe (tree identity +
version resolution) runs first; a mis-resolved lane skips loudly instead
of burning NPU time on a meaningless run.  The dflash and dspark-w4a8
spec-decode nodes were added 2026-09-15 after PR 16575's dflash/dspark
release-lane break (main-only `_build_uniform_attn_metadata` called
unconditionally) was invisible to the previous 4-node smoke.  A failed
smoke retries once on
the same tree (flake), then is triaged: traceback files inside the
adaptation diff → own-diff → adapter-fix round (shared 5-round budget);
files entirely outside the diff → upstream-inherited (the PR #16382
shape) → recorded in `quality_gate/release_smoke_inherited.json`, not
blocking.  Remote e2e mode self-skips (the container can't see the local
release worktree).  `MAIN2MAIN_RELEASE_TEST_CASES` overrides the case
list; empty list disables the smoke.

After the statics are green, the gate also runs the WIDE main-lane e2e
(`_run_gate_e2e`) — since 2026-09-15 the gate's regression e2e IS the
extended coverage set (the separate post-gate phase is gone; user
decision).  Trigger unchanged: the last step skipped/failed its per-step
e2e, or gate fixes edited the tree.  The per-step set only proves the
cases it contains (PR 16575 shipped green on pre_ci while upstream CI
failed legs it never touched).

"Edited the tree" is judged on the RUNTIME slice of the diff, not the whole
tree (run 48621545587: five static fix rounds edited 18 `tests/ut/**` files
and each one would have queued 20-40 min of NPU for a tree whose engine was
byte-identical).  `_e2e_coverage_sha` excludes only `tests/ut/**`, `docs/**`,
`.github/**` and `*.md`; `tests/e2e/**`, `examples/**` and every `conftest.py`
outside `tests/ut/` stay IN the slice, because the e2e cases themselves live
there and some import `examples/`.  The same sha is the e2e memo key, so a
unit-test-only fix neither re-arms the wide set nor invalidates a green
verdict; an unreadable sha counts as changed (conservative — one needless
e2e beats shipping a tree nobody re-verified).  `MAIN2MAIN_E2E_RUNTIME_SCOPE=0`
restores "any edit re-arms".

Case source (`extended_e2e.py`): by default the FIXED curated
`test_policy.json` `extended_e2e` key — 32 cases (19 one-card, 9 two-card,
4 four-card) weighted toward the surfaces that recently failed CI
(extract_hidden_states, gumbel, mamba, Kimi-K3 DSpark, DSparkSpeculator,
PCP; 2026-10-18 PR-CI feedback swap adds dspark/dflash/guided-decoding
anchors and drops the six phantom files plus the flaky SP precision nodes;
2026-09-16 trimmed 55 → 32), and excluding every `_310p` suite (the a3-16
pool absolutely cannot run 310P hardware paths — the exclusion is
structural, applied at runtime in BOTH modes, overrides included).
Curation is offline; runtime guards drop entries the per-step allowlist
already covers (drift), upstream `skip_tests` has since claimed, `_310p`
suites, or files missing from the tree.
`MAIN2MAIN_EXTENDED_MODE=full` opts into the whole-label resolver instead
(tree scan of `tests/e2e/pull_request/**/test_*.py` − `skip_tests` −
fixed-set coverage − `_310p` − blocklist, hours).  In both modes, cases
whose test file imports a module touched by the adaptation diff run first
(import-closure tier); the rest follow, both by estimated time ascending.
The gate does NOT pass `preserve_order` — the rolling scheduler re-sorts
the queue by LPT (more cards, then longer estimate) so the four-card
giants claim devices before small suites fill the pool behind them.
Estimates come from `estimated_times.yaml` (the dedicated table upstream
split out of `test_config.yaml`; both are read, dedicated wins).

Failure handling is the release-smoke triage applied to the wide set: one
delta re-run of the failed suites absorbs flakes; traceback files
entirely outside the adaptation diff → upstream-inherited (the PR 16382
shape) → recorded in `quality_gate/gate_e2e_inherited.json`, not
blocking; own-diff failures enter adapter-fix rounds
(`MAIN2MAIN_EXTENDED_FIX_ROUNDS`, default 3, re-running ONLY the failed
suites) with a wall-clock backstop (`MAIN2MAIN_EXTENDED_MAX_MIN`, default
360) and a stop-loss on an identical failing set; pytest exit 4
(collection error) suites are excluded from fix rounds permanently (when
only they remain, the triage verdict decides).  Each fix round re-checks
the gate statics when the tree changed.  Unlike the old post-gate phase
this runs INSIDE the gate: exhausting the budgets on an own-diff failing
set FAILS the gate — upstream CI verifies the inherited risk, not a
proven own regression.  One opt-in exception: `MAIN2MAIN_GATE_E2E_TOLERATE_FAILURES=N`
(default `0` = the strict rule above) accepts up to N still-red suites —
the verdict becomes `tolerated`, the suites land in `gate_e2e_result.json`
and the PR body's "Gate e2e" line, and the PR ships with upstream CI as
the verifier.  Statics failures, own-diff collection errors (broken
imports) and harness crashes are never tolerated, at any N.  Fixes stay
uncommitted (uniform with every other
gate fix); the gate's success path regenerates `gate_final_patch` from
the working tree.  Evidence: `quality_gate/gate_e2e_result.json` + a
"Gate e2e" section in `final_summary.md`/the PR body.
Every e2e round is bracketed by a `git status -uall` snapshot: untracked
files that appeared WHILE the tests ran (engine crash dumps, compile
output) are unstaged and appended to `.git/info/exclude` — never deleted,
never named in `GENERATED_ARTIFACT_DIRS` — with the list in
`artifact-quarantine.md`.  This is what keeps a ~1.9 MB non-UTF-8 dump out
of `git diff HEAD` (run 47524837508: the gate died one second after the
adapter's fix returned, discarding 4/4 adapted steps).  A flow-side crash
inside `_run_gate_e2e` now also writes `gate_e2e_crash.md` (traceback +
`git status -uall` + `git diff --numstat`) instead of only `str(exc)` in
the result json.
`MAIN2MAIN_EXTENDED_E2E=0` escapes to the LEGACY 23-case regression e2e
(`_run_e2e_test_for_final_gate`: same-tree flake retry + revert on
determinism).  The wide e2e is memoized by tree sha (a green or
inherited-suppressed tree is not re-run until the tree changes), as are
the statics and the smoke.

## Baseline rebase (flow-owned)

`schedule_main2main.yaml` no longer rebases `main2main_baseline` itself.
`resolve-source` only probes the ref and hands `source_ref=<baseline>`,
`base_ref=main` and `base_sha=<upstream>` to kickoff (the probed
`baseline_pin` only lands in the run summary), which exports
`MAIN2MAIN_BASELINE_REBASE_SHA`.  `initialize` runs
`scripts/utils/baseline_rebase.py::rebase_baseline` **before**
`original_ascend_ref` is computed — doing it later would count the baseline's
own sync commit (100+ files) as this run's adaptation.

Run #323 (2026-12-04) is why this moved: the workflow rebased the baseline,
hit a conflict, silently `git rebase --abort`ed and continued from
vllm-ascend main's older pin (`65ada0c4`, vLLM merged 11-24 instead of the
baseline's `5f898254`, 12-03).  The run planned 686 commits over 11 days,
spent 5h28m on 21 steps and shipped one commit.  A conflict is now a first
class outcome:

- clean replay → `mode=clean` (no adapter call; the common case);
- upstream main already pins a vLLM commit **at or ahead of** the baseline's
  (identical pins included) → `mode=main_ahead`, fresh mode: the branch is
  reset to upstream main and the run starts from main's pin, because replaying
  the baseline only re-opens a range main already covers.  The ancestry test
  runs in the **vLLM** checkout — the pins are vLLM SHAs and are not objects of
  the vllm-ascend repository — and an inconclusive comparison (pin commit
  missing, pin file empty) falls back to the replay with the reason recorded.
  This pin comparison runs **before** the "baseline already based on upstream"
  `noop` shortcut (run #348: the PR watcher had rebased the baseline onto
  current main, so `noop` short-circuited `main_ahead` and the run inherited
  the stacked duplicate adaptation layer; identical pins must always start
  from upstream main — user decision 2026-12-15).  `noop` is now only reached
  when main's pin is behind the baseline's (pending-PR state) or the
  comparison is unavailable.
  `MAIN2MAIN_BASELINE_MAIN_AHEAD=0` restores the replay;
- conflict → `adapter-rebase` role (`agents/rebase/SKILL.md`), up to
  `MAIN2MAIN_BASELINE_REBASE_ROUNDS` rounds, each with the conflict patch,
  both side diffs (`merge-base..baseline`, `merge-base..upstream`) and the
  upstream commit list.  Fresh session per round; a `fatal_reason` stops
  immediately.
- deterministic guards after every round and on the final tree: only
  conflicted files may be edited, no deletions, no new files, no conflict
  markers, Python files must parse, `.github/` may differ from upstream only
  in the two pin files, and both pins must equal the **baseline's** values (a
  rebase that takes main's pin re-opens the 11-day range) — a conflicted pin
  is resolved from the baseline commit before the adapter runs, never
  delegated;
- failure → `git rebase --abort`; `MAIN2MAIN_BASELINE_STRICT=1` (CI default)
  fails the run with the evidence path, `=0` resets to upstream and continues
  in fresh mode (loud warning).  `main_ahead` (main's pin at or ahead of the
  baseline's) and `fully_upstreamed` (every baseline commit dropped) also
  continue fresh without being treated as errors.  The reverse — a baseline
  pin NEWER than main's — is the **normal daily state** while the last
  main2main PR is unmerged (run #342 / PR 25740: planned from the baseline's
  `98477bfe`, not main's `9d86a6a3`): the baseline replays and keeps its pin.
  The old `baseline_ahead`→fresh branch was removed — its ancestry test
  queried the ascend repo for vLLM SHAs, so it never fired in CI, and had it
  fired it would have fresh-reset on every pending-PR run (the run #323
  shape, systematic).

Evidence lives in `workspace/baseline_rebase/result.json` plus per-round
patches/notes, and a "Baseline rebase" section is added to the PR body and
`final_summary.md`.

## PR CI closed loop

After `push_to_github` creates the PR, `_monitor_pr_ci` (`MAIN2MAIN_PR_WATCH`,
default on) runs the watcher (`pr_ci_monitor.watch_and_fix`): it polls the
PR's check-runs until terminal, then repairs the PR within budgets.  The
upstream CI stays the only test executor — the watcher runs no tests itself.

- **rebase conflict / CSRC drift** (cpu-ut/select-tests logs) — deterministic
  `git rebase` onto upstream main; conflicts go through one adapter-fix round
  (conflict files as error_logs), then lease-push + `main2main_baseline`
  write-back (the daily bot force-pushes the branch, so without the baseline
  write-back a fix would be ephemeral).
- **infra-shaped failures** (no test-failure signature in the job log) —
  `gh run rerun --failed`, budgeted.
- **content failures** — own-diff triage: root-cause files inside the
  adaptation diff → adapter-fix rounds (same payload contract as the gate,
  error_logs = fetched job logs); entirely outside it → upstream-inherited
  (#16382 shape), evidence + PR comment only.  An adapter-declared
  `env-flake` triggers a rerun instead of a push.
- `ci-gate` is an aggregator and never actionable by itself; exhausted/
  timeout/inherited endings post a deterministic PR comment.  Evidence:
  `workspace/pr_ci_watch/round-N/` + `pr_ci_watch_result.json`.
- Every watcher failure is recorded, never propagated — the run itself has
  already succeeded by the time it executes.

## Env flags worth knowing

| Var | Effect |
|---|---|
| `SKIP_AI_ANALYSIS=true` | Bypass opencode entirely; only deterministic ops run. Useful for debugging the Flow plumbing. |
| `SKIP_E2E_TEST=true` | `_run_e2e_test` returns True without touching NPU. |
| `PUSH_TO_GITHUB=true` + `GITHUB_REPO=owner/name` | Enables `push_to_github`; requires `gh` logged in. |
| `HEAD_FORK=org/name` | Fork repo to push to (default: `vllm-ascend-ci/vllm-ascend`). |
| `MAIN2MAIN_MODEL=provider/model` | opencode model (default: `deepseek/deepseek-flash`). Per-role overrides: `MAIN2MAIN_MODEL_ADAPT`, `MAIN2MAIN_MODEL_FIX`, `MAIN2MAIN_MODEL_REBASE`, `MAIN2MAIN_MODEL_REVIEW`. |
| `MAIN2MAIN_ADAPTER_TIMEOUT_MINUTES` | opencode adapter session wall cap in minutes (default: `60`, a runaway backstop only — a kill is FINAL, never retried). |
| `MAIN2MAIN_ADAPTER_NO_EDIT_MINUTES` | Kill a session that already edited the tree and then goes this many minutes without another edit (default: `15`, `0` disables) — the read-only-spin guard from run 48621545587's 45-min gate round. |
| `MAIN2MAIN_WORKSPACE` | Workspace root directory (default: `<repo>/workspace`). |
| `MAIN2MAIN_TEST_CASES` | Space-separated test paths to run. |
| `MAIN2MAIN_RELEASE_TEST_CASES` | Space/newline-separated e2e nodes for the gate's release-tag smoke (default: `test_policy.json` `release_smoke` key; empty disables the smoke). |
| `MAIN2MAIN_KEEP_BRANCH` | Skip `git reset --hard origin/main` in vllm-ascend setup. |
| `PR_LABELS` | Comma-separated labels for created PR (default: `main2main`). |
| `PR_DRAFT` | Create draft PR (default: `false`; normal PRs are open). |
| `MAIN2MAIN_PRE_CI_STATICS` | `1` restores per-step mypy + CPU-UT (default: `0` — deferred to the final quality gate, recorded as `skipped`/`deferred`). |
| `MAIN2MAIN_UT_GATE` | `0` disables UT in the final quality gate (default: `1`). With `PRE_CI_STATICS=0` this means UT runs nowhere — the gate prints a warning. |
| `MAIN2MAIN_GATE_FAILURE_PR` | `0` turns a static/UT gate failure's draft PR (for `/main2main --fix`) into a branch-only backup (default: `1`; the PR never updates `main2main_baseline`). |
| `MAIN2MAIN_GATE_FAILURE_BACKUP` | `0` disables pushing the `main2main_auto_*` backup branch on a gate failure (default: `1`; e2e/release-smoke failures always use this branch-only path). |
| `MAIN2MAIN_UT_SHARDS` | Contiguous shards per UT lane (default: `1` = the pre-2026-12 single-process batch, byte-compatible). A full lane is ~29.8k tests at a uniform ~27.6 ms/test, so `4` cuts a ~28 min pass to ~7 min; raise it only after the equivalence run on one tree (`failed_nodes` must match 1-vs-N). |
| `MAIN2MAIN_UT_LANES_PARALLEL` | `0` serializes the main and release UT batches (default: `1` — they are separate processes over separate vllm trees, so overlapping them halves the lane wall clock; the switch to flip when bisecting a concurrency-shaped failure). |
| `MAIN2MAIN_UT_SERIAL_CONFIRM` | `0` disables the gate's serial re-confirmation of parallel-lane UT failures (default: `1` — parallel-first; on failure the union of both lanes' failed nodes is re-run with `lanes_parallel=False` and failures that disappear are recorded as cross-lane environment collisions in `serial_confirmation`; reduced rounds run serial up front; timeout/collection-crash failures are never auto-cleared). |
| `MAIN2MAIN_UT_RELEASE_INSTALL` | How the release tree's `requirements/common.txt` is applied to the shared UT venv (default: `missing` = only distributions the venv lacks; `versions` = also reconcile version mismatches, but never a downgrade and never a shared runtime pin; `0` disables). The venv is `--system-site-packages`, so a release pin older than main's would shadow the image for BOTH lanes. |
| `MAIN2MAIN_GATE_PARALLEL_STATICS` | `0` restores the serial `format → mypy → mypy-tests-imports → vllm-imports → ut` order in the gate (default: `1` — the four read-only checks run concurrently after `format`, so a round costs `max(mypy, ut)` instead of the sum). |
| `MAIN2MAIN_E2E_RUNTIME_SCOPE` | `0` restores "any gate edit re-arms the wide e2e" (default: `1` — only a RUNTIME edit does; `tests/ut/**`, `docs/**`, `.github/**` and `*.md` are outside the slice, so a unit-test-only static fix keeps the e2e verdict and its memo hit). |
| `MAIN2MAIN_GATE_CONFIRM_FULL` | `0` skips the full certification pass after a green REDUCED gate fix round (default: `1`; skipping it accepts that the un-rerun checks are unverified). |
| `MAIN2MAIN_RELEASE_GATE` | `0` skips all release-lane validation: no release worktree use in pre_ci/gate (default: `1`; the worktree is still built). |
| `MAIN2MAIN_BASELINE_REBASE_SHA` | Upstream main SHA the baseline must be rebased onto; set by `schedule_main2main.yaml` (fresh mode leaves it empty). Empty = no rebase (local CLI). |
| `MAIN2MAIN_BASELINE_REBASE_AI` | `0` disables the adapter and fails (or falls back) on the first conflict instead of resolving it (default: `1`). |
| `MAIN2MAIN_BASELINE_REBASE_ROUNDS` | Conflict-resolution rounds for the baseline rebase (default: `3`, fresh session each). |
| `MAIN2MAIN_BASELINE_STRICT` | `1` fails the run when the baseline rebase cannot be resolved (default in CI); `0` resets the branch to upstream and continues in fresh mode with a warning. |
| `MAIN2MAIN_BASELINE_REBASE_MAX_MIN` | Wall-clock budget for the baseline rebase adapter rounds in minutes (default: `45`). |
| `MAIN2MAIN_BASELINE_MAIN_AHEAD` | `0` restores replaying the baseline when upstream main's vLLM pin is at or ahead of the baseline's (default: `1` — the branch is reset to upstream main and the run starts from main's pin, `mode=main_ahead`; identical pins count as ahead, and this comparison runs BEFORE the ancestry `noop` check so it also fires when the baseline already sits on main — run #348). The comparison runs in the vLLM checkout; an inconclusive one falls back to the replay. |
| `MAIN2MAIN_RELEASE_UT_BASELINE` | `0` disables the `release_ut_baseline.json` allowlist — release-lane UT failures then block (default: `1`). |
| `MAIN2MAIN_UT_RELEASE_INHERIT_MAIN` | `0` stops the release lane from exempting nodes this run's main-lane snapshot (`base_ut_failures.json`) already fails (default: `1` — exempted only while both lanes report the same exception kind, so a release-only contract break still blocks; run 48709591650 lost its PR on 152 release-lane copies of main's own baseline). |
| `MAIN2MAIN_UT_LOG_GUARD` | `0` disables the `ut_namespace` plugin's `FileHandler` log-dir guard (default: `1` — a handler whose `delay=True` file lives in a test's deleted temp dir gets its directory re-created at open time instead of raising `FileNotFoundError` into an unrelated test). |
| `MAIN2MAIN_UT_PORT_CLEANUP` | `0` disables the UT fixed-port orphan cleanup (default: `1`, Linux `/proc` only). Each pytest batch runs in its own process session and its process group is killed on every exit path (normal, timeout, exception), with output redirected to files so a leaked child cannot hold a PIPE open; the coordinator additionally sweeps LISTEN sockets on the fixed proxy ports between serial lane groups, kills only matching proxy/uvicorn/repo processes, and records actions in `quality_gate.json` `port_cleanup` (run 50227678329: main lane left uvicorn on 19181, release lane failed 8 layerwise-proxy setups both in serial confirmation and the reduced round). |
| `MAIN2MAIN_UT_FIXED_PORTS` | Comma/space-separated extra fixed ports for the UT port cleanup (default list `19001,19002,19080,19101,19102,19181` plus additions; `0` disables the list). Ports named in an `Address already in use` transcript are added automatically. |
| `MAIN2MAIN_BROKEN_IMPORTS_FULL` | `0` reverts the broken-import check to diff-only (default: `1` — every `from vllm.X` under `vllm_ascend/` is existence-checked, so an upstream deletion on an unchanged file is caught). |
| `MAIN2MAIN_MYPY_ENV_BASELINE` | `0` disables the `mypy_env_baseline.json` allowlist (default: `1` — `[import-untyped]`/`[import-not-found]` for `acl`, `hixl`, `vllm_ascend.vllm_ascend_C` are reported but never block). |
| `MAIN2MAIN_SECURITY_SHAPES` | `0` disables the security-shape check in both lanes (default: `1`) — an added-lines AST scan for the CI CodeQL gate's literal blocking shapes (bind to all interfaces, PR 26608), aligned with `codeql_gate.py`'s semantics: a shape the same file carries outside the added lines exempts the file (the line-independent `(rule, path)` key), `# codeql[...]` suppressions are honored, data-flow shapes stay CI's job. |
| `MAIN2MAIN_RUN_TESTS_REMOTE` | Run tests on a remote host via SSH (`user@host` or `env`). |
| `MAIN2MAIN_REMOTE_HOST`, `MAIN2MAIN_REMOTE_CONTAINER` | SSH host and container for remote e2e tests. |
| `MAIN2MAIN_PR_WATCH` | `0` disables the post-push PR CI closed loop (default: `1`). |
| `MAIN2MAIN_PR_WATCH_TIMEOUT_MIN` | Overall watcher budget in minutes (default: `360`). |
| `MAIN2MAIN_PR_WATCH_ROUND_TIMEOUT_MIN` | Per CI round (one head sha) poll timeout (default: `200`). |
| `MAIN2MAIN_PR_WATCH_FIX_ROUNDS` | Adapter-fix/rebase fix rounds (default: `2`). |
| `MAIN2MAIN_PR_WATCH_RERUNS` | Infra rerun budget (default: `2`). |
| `MAIN2MAIN_PR_WATCH_POLL_SEC` | Check-run poll interval seconds (default: `300`). |
| `MAIN2MAIN_PR_WATCH_BASELINE` | `0` skips the `main2main_baseline` write-back after an accepted fix (default: `1`). |
| `MAIN2MAIN_PR_WATCH_COMMENT` | `0` skips the PR comment on exhausted/timeout/inherited (default: `1`). |
| `MAIN2MAIN_FIX_MAX_ARTIFACT_MB` | Download budget for the `selected-test-logs-*` bundles the `/main2main --fix` scan pulls before classifying (default: `512`; `0` = unrestricted). Over-budget bundles are skipped with a note in `scan.json`, and the job log stays the only channel. |
| `MAIN2MAIN_FIX_COVERAGE_CHECK` | `0` disables the apply stage's fix-summary coverage check (default: `1` — when the agent's `fix-summary.json` does not account for every failing check of the scan, one bounded agent retry runs with the uncovered checks named in its prompt; PR 25714's round 1 fixed only the main lane and burned a full extra round). |
| `MAIN2MAIN_FIX_AGENT_TARGETS` | `0` restores the scan-time refusal for a content test job whose log yields no parsable pytest target (default: `1` — the blind check is flagged `needs_target_extraction` and the apply stage's agent extracts the failed node ids from the raw log itself, validated against the worktree; the refusal only fires when the agent cannot resolve one either, with `agent-analysis.json` as evidence; PR 26608's `-q -rs` FAILURES-section shape is why this exists). |
| `MAIN2MAIN_REVIEW_GATE_RETRY` | `0` restores the single-shot ruff gate in `--resolve-review` (default: `1` — a ruff error that survives the auto-fix gets ONE bounded retry round with the gate output in the prompt; two PR 25714 rounds failed byte-identically on a SIM105 whose auto-fix ruff itself marks unsafe, so a blind re-run buys nothing). |
| `MAIN2MAIN_REBASE_GATE_RETRY` | `0` restores the single-shot ruff gate in `--rebase` (default: `1` — a ruff error that survives the auto-fix gets ONE bounded retry round via `agent.build_rebase_retry_prompt` before the tree is abandoned; PR 26608: git auto-merged the same adaptation on both sides worded differently, the duplicate keyword arguments surfaced only at the gate, and no agent round was left to delete one copy — the retry's transcript lands in `/tmp/main2main-rebase/agent-trace-retry.jsonl`). |
| `MAIN2MAIN_FIX_COLLAPSE_GROUPS` | `0` keeps `select_tests.py`'s load-balanced bucket fan-out in the `/main2main --fix` verification (default: `1` collapses to one runner job per card-type family, onto the family's largest runner — the bucket `count`s are full-PR-CI parallelism and wasted up to 24 verify jobs on 15 failed targets, PR 24841 run 48033319467; the family key is the partition name minus its card count, so `a3-8`/`a5-*` fold with no registration and a single-group family keeps its own runner). |
| `MAIN2MAIN_FIX_SCOPED_VERSIONS` | `0` restores the cross-version verification of the `/main2main --fix` targets (default: `1` routes and verifies each failed target only on the vLLM version(s) it actually failed on, via the scan's `version_targets` map and the apply stage's `verify_matrix` output; a partial or absent map falls back to the cross product). |
| `MAIN2MAIN_FIX_MYPY_GATE` | `0` disables the apply stage's local mypy gate (default: `1` — the repo's pre-commit hooks never run mypy, it is a separate CI job step, so the gate mirrors it locally over the fix's changed files: fetches the vllm source at the pin, runs the CI mypy flags, feeds findings through the ONE bounded gate-retry and blocks the push when they survive; fail-open on tooling errors, CI mypy stays the gate; PR 25740's shim restore round was ruff-green locally and CI-mypy-red). |
| `MAIN2MAIN_FIX_RUNTIME_GUARD` | `0` disables the target-less-round runtime guard (default: `1` — a scan with no test targets routes no verification, so the apply stage token-compares every runtime-slice file against HEAD and REFUSES the push when code actually changed and the guard set is empty — no tests/ut file imports the changed modules, so nothing in the chain could verify the change; comment-only edits like the sanctioned `# type: ignore[attr-defined]` shape pass, and a non-empty guard set turns the round into a verifiable one instead of refusing it; PR 25740's deletion round shipped untested runtime edits this way and broke cpu-ut). |
| `MAIN2MAIN_FIX_GUARD_SET` | `0` disables the fix chain's guard set (default: `1` — every `tests/ut/**/test_*.py` importing a `vllm_ascend` module the fix semantically changed is merged into every verification leg, capped at 12 files ranked most-related-first and recorded in `guard-set.txt`; PR 25714's targeted verification went green while 7 previously-green tests failed the pushed head's full cpu-ut batch on stale `.hisparse_resident` assertions the fix's shim remap had invalidated). |
| `MAIN2MAIN_FIX_PRE_REBASE` | `0` restores the fix chain's old no-pre-rebase behavior (default: `1` — the apply stage rebases the workspace onto current main via `rebase.pre_rebase` BEFORE the agent round, adapter-resolving conflicts the same way `--rebase` does; an unresolvable pre-rebase stops the chain with a `--rebase` pointer instead of burning the agent round on a branch whose verify legs are guaranteed to die at "Rebase on main snapshot" — PR 25909's round 1 fixed 85 targets and all 6 verify legs then failed on an upstream landing in the same file one hour earlier). |
| `MAIN2MAIN_REVIEW_PRE_REBASE` | `0` restores the resolve-review chain's old no-pre-rebase behavior (default: `1` — the branch is rebased onto current main before the agent round and the CI config snapshot is taken after that rebase, so main-side `.github/` changes are the baseline rather than "agent CI edits"; when the agent changes nothing but the rebase moved the branch, the rebased head is pushed and CI re-armed with a `/ci run` comment as a rebase-only round — the PR-25072 refusal of a `fixed`-claiming resolution over a clean tree still applies). |
| `MAIN2MAIN_EXTENDED_E2E` | `0` reverts the gate's main e2e to the legacy 23-case regression set (default: `1` runs the wide 32-case set with triage). |
| `MAIN2MAIN_GATE_E2E_TOLERATE_FAILURES` | Up to N still-red gate-e2e suites are accepted (`tolerated`, recorded in the PR body) instead of blocking the PR (default: `0` — the 2026-10-15 "red e2e does not ship" rule). Never tolerates statics failures, own-diff collection errors or harness crashes. |
| `MAIN2MAIN_EXTENDED_MODE` | `fixed` (default) runs the curated `test_policy.json` `extended_e2e` set (~19min); `full` resolves the whole label minus subtraction (hours). |
| `MAIN2MAIN_EXTENDED_FIX_ROUNDS` | Adapter-fix rounds for extended e2e failures after the first round (default: `3`). |
| `MAIN2MAIN_EXTENDED_MAX_MIN` | Extended e2e wall-clock backstop in minutes, `0` = off (default: `360`). |
| `MAIN2MAIN_EXTENDED_TEST_CASES` | Space/newline-separated extended e2e cases replacing both sources entirely (drift guards still apply). |
| `MAIN2MAIN_EXTENDED_INCLUDE_SKIPPED` | `1` keeps upstream `skip_tests` files in the `full`-mode set (default: `0`; no effect in `fixed` mode). |
| `MAIN2MAIN_TEST_SCHEDULER` | `rounds` restores the legacy round-barrier e2e scheduler (default: `rolling` — suites dispatch as devices free up). |
| `MAIN2MAIN_E2E_STOPLOSS_ROUNDS` | Consecutive e2e rounds allowed to report the same failing set before the step is abandoned (default `3`; `2` restores the old rule). |
| `MAIN2MAIN_E2E_CONFIRM_FULL` | `0` skips the full-allowlist confirmation round after a green reduced fix round (default `1`; the final gate then is the only sweep). |
| `MAIN2MAIN_MYPY_VENV` | Persistent mypy lint venv directory (default: `<workspace>/mypy_venv`; built once, rebuilt when triton-ascend's numpy constraint moves). |
| `MAIN2MAIN_MYPY_NUMPY` | Override the numpy spec installed in the mypy lint venv (default `==1.26.4`: current triton-ascend nightly declares bare `numpy`, so the flow pins the CI lint image's known-good numpy; numpy 2.x stub PEP 695 syntax errors under `--python-version 3.10/3.11` are also ignored as environment noise instead of letting an adapter edit `mypy.ini`). |

## Conventions

- Python 3.10–3.13. Uses `uv`. The `.venv/` at repo root is the uv venv — don't recreate.
- No lint/typecheck/test commands are wired up. Verify changes by `SKIP_E2E_TEST=true SKIP_AI_ANALYSIS=true kickoff ...` against a small synthetic commit range.
- All adapter outputs that need persistence go through `scripts/utils/utils.py` filename constants; introducing a new artifact means adding a constant there first.
- vllm-ascend version guards must use `vllm_version_is("{release_tag}")` exactly — `pre_ci_check` will reject any new `vllm_version_is(...)` call whose tag doesn't match `state.release_tag`.
- Three adaptation-shape rules are enforced in THREE layers (generation `agents/adapter/SKILL.md` + `adaptation-patterns.md` §0/§15.6-15.7, review `agents/adapter-qa/SKILL.md` Q1/Q6/Q7 + `gate-maintainability.md` + `review-lessons.md` §10.7-10.9, mechanism `pre_ci_check.py::_check_maintainability` advisories `new_def`/`new_env_var`/`new_patch_file`/`new_patch_entry`):
  1. a contract difference is a `vllm_version_is` branch at the call/return site — any newly added `def` (helper, `_compat`/`_impl` variant, probe) is a finding;
  2. no new `VLLM_ASCEND_*` env var (especially a key in `vllm_ascend/envs.py`) — that file is configuration surface, and a missing wheel in this container is an environment problem;
  3. no new file under `vllm_ascend/patch/**` and no new patch registration — extend the existing module with a guarded branch.
  Rules 2/3 are BLOCKING in adapter-qa and the gate; the only exception channel is a `# main2main-justification: <concrete reason>` marker on the offending line, the line above it, or the top of a new file. `_check_maintainability` suppresses its own advisory for a marked shape but never blocks (`violations` stays empty by design).

## Don'ts

- Forget to `pip install -e .` after restructuring the code.
- Don't keep `workspace/` paths between runs; they vanish on `initialize`.
- Don't add `{var}` placeholders to SKILL.md that aren't passed into `_build_prompt`'s ctx dict, or `format_map` will KeyError.
- Don't commit anything under `workspace/`, `output/`, `.venv/`, or `.env` (already gitignored).
