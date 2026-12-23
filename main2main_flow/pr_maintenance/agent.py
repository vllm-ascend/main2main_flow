"""One-shot opencode invocation for the review-resolution round.

``scripts/agent/opencode_adapter.py`` owns the long, session-based adaptation
runs (streaming JSONL, retries, provider-error classification).  A review
resolution is a single, bounded round that must report its process status back
to the PR, so it uses this smaller variant: one ``opencode run`` call whose
return code and stderr drive the comment the caller publishes.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from .workspace import git

DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash"
AGENT_TIMEOUT_MINUTES = 40
# Linux caps one argv element at 128 KiB; above this the prompt goes to stdin.
LARGE_PROMPT_CHARS = 100_000
AGENT_SUMMARY_FILE = Path("/tmp/main2main-review/resolution.json")
FIX_SUMMARY_FILE = Path("/tmp/main2main-fix/fix-summary.json")


def detect_auto_flag() -> str:
    """Return the opencode non-interactive flag supported by this CLI."""
    result = subprocess.run(["opencode", "run", "--help"], capture_output=True, text=True, timeout=30)
    return "--auto" if "--auto" in (result.stdout + result.stderr) else "--dangerously-skip-permissions"


def run_agent(prompt: str, workspace: Path, model: str = DEFAULT_MODEL) -> subprocess.CompletedProcess:
    """Run the opencode agent against the PR worktree."""
    command = ["opencode", "run", "--format", "json", "--model", model, detect_auto_flag()]
    options = {
        "cwd": str(workspace),
        "capture_output": True,
        "text": True,
        "timeout": AGENT_TIMEOUT_MINUTES * 60,
    }
    if len(prompt) > LARGE_PROMPT_CHARS:
        # opencode reads the message from stdin when it is passed that way.
        return subprocess.run(command, input=prompt, **options)
    # Keep stdin closed so the agent cannot block waiting for interactive input.
    return subprocess.run([*command, "--", prompt], stdin=subprocess.DEVNULL, **options)


def load_resolution() -> dict:
    """Load the agent's per-item resolution report if it wrote one."""
    try:
        return json.loads(AGENT_SUMMARY_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


def load_fix_summary() -> dict:
    """Load the fix agent's summary report if it wrote one."""
    try:
        return json.loads(FIX_SUMMARY_FILE.read_text())
    except (OSError, json.JSONDecodeError):
        return {}


TRACE_LIMIT = 2_000_000
# Bounds for the "the agent changed nothing" diagnostic: the transcript tail
# is JSONL (it repeats the prompt) and the comment must stay readable.
_NO_CHANGES_TRANSCRIPT = 6000
_NO_CHANGES_COMMENT = 2000


def write_trace(output: str, path: Path) -> None:
    """Persist the agent's JSONL transcript, head and tail capped.

    ``run_agent`` captures the transcript, so without this it is lost the
    moment the process exits — which left "the agent made no changes"
    undiagnosable (PR 24841).  The job log stays readable: the caller points at
    this file, it does not print it.
    """
    if not output:
        return
    data = output
    if len(data) > TRACE_LIMIT:
        half = TRACE_LIMIT // 2
        data = f"{data[:half]}\n... [trace truncated: {len(output)} chars] ...\n{data[-half:]}"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(data, encoding="utf-8", errors="replace")
    except OSError as exc:  # a lost trace must never fail the round
        print(f"[main2main-pr] could not write {path}: {exc}", file=sys.stderr)


def entry_sha(workspace: Path) -> str:
    """Return the HEAD the agent starts from (empty when unavailable)."""
    try:
        return git(workspace, "rev-parse", "HEAD").strip()
    except (RuntimeError, OSError):
        return ""


def recover_agent_commit(workspace: Path, entry: str) -> str:
    """Fold a commit the agent made back into the working tree.

    The prompt tells the agent not to commit (the harness owns the commit and
    signs it for DCO), but an agent that commits anyway leaves a clean
    worktree — which ``changed_paths`` reads as "no changes", so the round is
    reported as a no-op and nothing is pushed (PR 24841: the summary described
    the fix, the tree looked untouched; PR 25072: the resolve-review round
    quoted "Applied three targeted fixes" over an unchanged tree).  A soft
    reset turns that dead end into the normal path.
    """
    if not entry:
        return ""
    try:
        head = git(workspace, "rev-parse", "HEAD").strip()
        if head == entry:
            return ""
        count = git(workspace, "rev-list", "--count", f"{entry}..HEAD").strip() or "1"
        git(workspace, "reset", "--soft", entry)
    except (RuntimeError, OSError) as exc:
        print(f"[main2main-pr] agent commit recovery failed: {exc}", file=sys.stderr)
        return ""
    return f"folded {count} agent commit(s) back into the working tree"


def no_changes_report(workspace: Path, entry: str, result, evidence_root: Path) -> str:
    """Explain why a finished agent left no tree change, and persist it.

    "made no code changes" used to be a dead end: the transcript was captured
    and dropped, so the comment only quoted the agent's own summary.  Collect
    the git view plus the transcript tail — an agent-made commit, a failed tool
    call and an edit in some other checkout look different here.
    """

    def run(*args: str) -> str:
        try:
            return git(workspace, *args).strip()
        except (RuntimeError, OSError):
            return ""

    sections = [
        ("git status --porcelain -uall", run("status", "--porcelain", "-uall")),
        ("git log --oneline -5", run("log", "--oneline", "-5")),
        ("git reflog -10", run("reflog", "-10")),
        ("git stash list", run("stash", "list")),
        (
            f"git rev-list --count {entry[:12] or '<entry>'}..HEAD",
            run("rev-list", "--count", f"{entry}..HEAD") if entry else "",
        ),
    ]
    # The workflow's own checkout sits next to the workspace; an agent that
    # edited it instead would leave this dirty.
    stray = Path("/__w/vllm-ascend/vllm-ascend")
    if stray.is_dir():
        try:
            status = git(stray, "status", "--porcelain", "-uall").strip()
            sections.append((f"{stray} status --porcelain", status))
        except (RuntimeError, OSError):
            pass
    transcript = (getattr(result, "stdout", "") or "")[-_NO_CHANGES_TRANSCRIPT:]

    report = ["# Why the agent left no tree change", ""]
    for title, value in sections:
        report += [f"## {title}", "", "```", value or "(empty)", "```", ""]
    report += ["## agent transcript (tail)", "", "```", transcript or "(empty)", "```", ""]
    try:
        evidence_root.mkdir(parents=True, exist_ok=True)
        (evidence_root / "no-changes.md").write_text("\n".join(report), encoding="utf-8")
    except OSError as exc:
        print(f"[main2main-pr] could not write no-changes.md: {exc}", file=sys.stderr)

    compact = "\n".join(f"{title}: {value or '(empty)'}" for title, value in sections)
    return "The worktree is unchanged. Diagnostics:\n\n```\n" + compact[:_NO_CHANGES_COMMENT] + "\n```"


def build_prompt(
    findings: list[dict],
    threads: list[dict],
    workspace: Path | None = None,
    gate_retry: str = "",
) -> str:
    """Build the agent prompt that addresses the collected feedback.

    *workspace* is stated explicitly (and self-checked) because an agent that
    commits its own edits or edits another checkout finishes "successfully"
    with an unchanged worktree, which the caller can only read as a no-op
    (PR 25072: the summary claimed "Applied three targeted fixes" over a
    clean tree and nothing was pushed).

    *gate_retry* carries the ruff output of a rejected first attempt so the
    retry round knows exactly what the lint gate refused (the fix chain's
    ``gate_retry`` convention; PR 25714's review rounds failed byte-identically
    without it — the agent just rewrote the same ``try``-``except``-``pass``).
    """
    lines = [
        "You are resolving review feedback on a vLLM Ascend main2main pull request.",
        "",
        "Rules:",
        "- Make the smallest correct code changes that address the feedback.",
        "- Address only the feedback listed below. Do NOT fix pre-existing",
        "  vllm-ascend-main issues you notice along the way — report them in",
        "  the summary instead; they belong in a separate ascend PR. Never",
        "  lower a test's pass bar (baselines, thresholds, golden values) or",
        "  disable a feature (warmup, a kernel, a config default, an env flag)",
        "  to satisfy a finding, and never edit test code/config to work",
        "  around an environment problem.",
        "- Do not touch .github/ workflows or configuration.",
        "- Do not reformat unrelated code or add unrelated files.",
        "- Do not run git commit or git push; the harness commits and publishes.",
        "- Run `ruff check` and `ruff format` on the Python files you change when ruff is available.",
    ]
    if workspace is not None:
        lines += [
            f"- The repository is checked out at {workspace}; edit files only there.",
            "- Every other checkout on this machine is read-only — an edit outside",
            "  the workspace is lost and makes this round look like a no-op.",
            f"- Before writing the summary, run `git -C {workspace} status --porcelain`;",
            "  if none of your edits are listed, you edited the wrong tree — fix that first.",
        ]
    lines += [
        f"- After editing, write {AGENT_SUMMARY_FILE} with this schema:",
        '  {"items": [{"id": "F001", "status": "fixed|needs-discussion", "note": "..."}], "summary": "..."}',
        "  Every finding and every human review thread must have its own item: use",
        '  the exact finding id (for example "F001") or the exact "thread_id" value',
        '  from "Human review threads" (for example "PRRT_..."). Do not abbreviate',
        "  ids, do not substitute a comment id, and do not omit items while the",
        "  summary claims fixes.",
        "- status must be exactly fixed or needs-discussion, with a short note",
        "  saying what changed (fixed) or what is still open (needs-discussion).",
        "- A thread is only marked fixed when the code change truly addresses it,",
        "  and summary must not claim an item was addressed unless its item is fixed.",
        "",
        "AI review findings:",
        json.dumps(findings, indent=2, ensure_ascii=False),
        "",
        "Human review threads:",
        json.dumps(threads, indent=2, ensure_ascii=False),
    ]
    if gate_retry:
        lines += [
            "",
            "The ruff/pre-commit gate rejected the current tree:",
            "",
            gate_retry,
        ]
    return "\n".join(lines)


def build_fix_prompt(
    evidence: dict,
    round_no: int,
    gate_retry: str = "",
    coverage_retry: str = "",
    workspace: Path | None = None,
    gate_kind: str = "",
) -> str:
    """Build the agent prompt for one CI-fix round.

    *evidence* is the scan stage's ``scan.json``; its ``digest`` carries the
    failing-job summary and points at the log files the scan stage copied
    into the workspace's ``evidence/`` directory.  *workspace* is stated
    explicitly (and self-checked) because an agent that edits another checkout
    finishes "successfully" with an unchanged worktree, which the caller can
    only read as a no-op.  *gate_kind* names the local gate whose output
    ``gate_retry`` carries (``pre-commit`` / ``mypy``) so the retry prompt
    does not blame ruff for a mypy finding.  The rules also demand a
    root-cause attribution per failure (upstream / pre-existing / env) and
    forbid the three rejected shortcuts outright (a lowered test bar, a
    disabled feature, a test edit that works around the environment) —
    those are human decisions in a separate ascend PR, never CI fixes.
    """
    lines = [
        "You are fixing the failing CI of a vLLM Ascend main2main pull request.",
        "",
        "Rules:",
        "- Fix the root cause of each failure with the smallest correct change.",
        "- Attribute every failure BEFORE fixing: upstream-change (this PR's",
        "  upstream range introduced it — fix it here), ascend-pre-existing",
        "  (reproduces on vllm-ascend main independent of this PR — report it",
        "  in your summary, do NOT fix it in this PR), or environment (a",
        "  container/driver/port/resource/concurrency problem — do NOT edit",
        '  code or test config; give the check disposition "infra").',
        "- Never lower a test's pass bar (throughput/performance/accuracy",
        "  baselines, thresholds, golden values, relaxed assertions) and never",
        "  disable a feature (warmup, a kernel, a code path, a config default,",
        "  an env flag) to make a check green — no exceptions, not even with",
        "  evidence of an upstream-induced fluctuation. If the root cause",
        "  genuinely seems to require one, say so in the summary instead: it",
        "  is a human decision in a separate ascend PR, not a CI fix.",
        "- Every failing check in the digest names the vLLM lane it failed on; EACH",
        "  check must be addressed — fix it, or state in your summary why it cannot",
        "  be fixed here. Silently leaving one for a later round is a failed round.",
        "- A target that fails on only one vLLM lane is a version-contract",
        "  difference: branch with `vllm_version_is(\"<tag>\")` at the call/return",
        "  site, and make sure the fix changes the behaviour of the lane that",
        "  failed — a change that only affects the other lane is a no-op here.",
        "- mypy runs in CI over vllm_ascend/, examples/ and tests/ even though",
        "  the local gates here (ruff + the pre-commit hooks) never run it. When",
        '  it flags `Module has no attribute "X"  [attr-defined]` on a',
        "  module-attribute assignment, that assignment is usually a load-bearing",
        "  compat shim bridging a vLLM rename — the tests depend on it. NEVER",
        "  delete or hollow it out to silence mypy (check `git log -p` on the",
        "  file first). Make it type-clean instead: append",
        "  `# type: ignore[attr-defined]` to the flagged line (a comment cannot",
        "  change runtime behaviour), or rewrite it as",
        '  `module.__dict__["X"] = module.Y` (mypy does not check dict writes;',
        "  the runtime effect is identical).",
        "- A CodeQL gate finding (the evidence names 'CodeQL finding (new):",
        "  py/<query> at <path>:<line>') is a security-shape defect in this PR's",
        "  own code, never an environment problem. Fix the flagged line: bind",
        "  sockets to the loopback address ('127.0.0.1') instead of all interfaces",
        "  ('', '0.0.0.0', '::'), or validate/allowlist user-provided URLs. Only",
        "  when the flagged shape is genuinely required, suppress with the",
        "  standard CodeQL inline annotation plus a concrete justification.",
        "  A tests/ut finding is verified by its own test file in this round —",
        "  keep that test green.",
        "- When your fix changes runtime code under vllm_ascend/, the verification",
        "  additionally re-runs every tests/ut test file importing the changed",
        "  module(s) — previously-green tests your change could newly affect. If",
        "  the fix renames or remaps a value those tests assert, update their",
        "  expectations in this same round instead of leaving them for the",
        "  verification to find.",
        "- Do not touch .github/ workflows or configuration; when the root cause",
        "  lives there, report it in your summary instead of editing it.",
        "- Do not reformat unrelated code or add unrelated files.",
        "- Read the referenced evidence log files before changing code.",
        "- Do not run git commit or git push; the harness commits and publishes.",
        "- Run `ruff check` and `ruff format` on the Python files you change when ruff is available.",
    ]
    if workspace is not None:
        lines += [
            f"- The repository is checked out at {workspace}; edit files only there.",
            "- Every other checkout on this machine is read-only — an edit outside",
            "  the workspace is lost and makes this round look like a no-op.",
            f"- Before writing the summary, run `git -C {workspace} status --porcelain`;",
            "  if none of your edits are listed, you edited the wrong tree — fix that first.",
        ]
    evidence_head = str(evidence.get("evidence_head_sha") or "")
    current_head = str(evidence.get("head_sha") or "")
    if (
        evidence_head
        and current_head
        and evidence_head[:12].lower() != current_head[:12].lower()
    ):
        lines += [
            f"- The failure evidence was collected on previous head `{evidence_head[:12]}`;",
            f"  the workspace is the current head `{current_head[:12]}` (it may already contain",
            "  partial fixes, for example from a review-resolution round). Re-check each",
            "  failing check against the current tree before editing: do not revert or",
            "  duplicate existing fixes.",
        ]
    blind = [str(name) for name in evidence.get("needs_target_extraction") or []]
    if blind:
        lines += [
            "- The deterministic parser could not read a pytest target from the log",
            "  of these failing check(s):",
            *[f"  - {name}" for name in blind],
            "  Their logs still carry the failures. Read each full log (the digest",
            "  points at it) and extract every FAILED pytest node id yourself —",
            "  `tests/...py::test_name[param]` shapes, e.g. from a FAILURES section",
            "  header or a traceback. Report them in your summary as",
            '  "check_targets": {"<check name>": ["tests/...", ...]}.',
            "  Only real test failures count (an assertion/exception raised by a",
            "  test). Runner/container errors (e.g. 'execCpToPod', 'Executing the",
            "  custom container implementation failed') are NOT test failures: a",
            '  check whose log shows only those gets disposition "infra" and an',
            "  empty check_targets list — it is rerun, not fixed.",
        ]
    lines += [
        f"- After editing, write {FIX_SUMMARY_FILE} with this schema:",
        '  {"summary": "...", "files": ["..."], "targets_fixed": ["tests/..."], "notes": "...",',
        *(
            ['   "check_targets": {"<check name>": ["tests/...::node", ...]},']
            if blind
            else []
        ),
        '   "items": [{"check": "<failing check name>", "lane": "<vllm ref it failed on>",',
        '              "root_cause": "...",'
        '              "attribution": "upstream|pre-existing|env",'
        f'              "disposition": "{"fixed|not-fixable|test-deleted" + ("|infra" if blind else "")}",',
        '              "note": "..."}]}',
        "  Write exactly one item per failing check from the digest — the harness",
        "  checks the summary covers every one of them before verifying.",
        "",
        f"CI-fix round {round_no}.",
        "",
        evidence.get("digest", ""),
    ]
    if round_no > 1:
        lines += [
            "",
            "A previous fix round already ran; its commit is the HEAD you start from.",
            "Inspect it first (`git log --oneline -5`, `git show`) so you understand what",
            "was already tried — the failures below survived it, do not repeat the same fix.",
        ]
    if not evidence.get("targets") and not blind:
        lines += [
            "",
            "This round has NO test targets — the failing checks carry no pytest",
            "failures, so the write-back would push without any test verification.",
            "Keep the fix behaviour-preserving on runtime paths (comments,",
            "`# type: ignore[...]`, docs): a semantic runtime change is refused",
            "before the push. If the root cause genuinely needs runtime code, say",
            "so in the summary item for that check instead of editing it.",
        ]
    if gate_retry:
        lines += [
            "",
            f"The {gate_kind or 'ruff/pre-commit'} gate rejected the current tree:",
            "",
            gate_retry,
        ]
        if gate_kind in ("", "ruff", "pre-commit"):
            lines += [
                "",
                "If the report names a DUPLICATE (repeated keyword argument, repeated",
                "dict key, doubled import block): the pre-rebase auto-merged the same",
                "adaptation onto both sides of the branch — it had already landed on",
                "main through another pull request, worded slightly differently, so",
                "git kept both copies without flagging a conflict. Delete ONE copy",
                "(prefer the main/upstream wording, re-apply any branch-only nuance on",
                "top); NEVER keep both copies — a duplicate keyword argument is a",
                "syntax error and a repeated dict key silently overwrites a value.",
            ]
    if coverage_retry:
        lines += [
            "",
            "Your summary did not account for every failing check from the digest:",
            "",
            coverage_retry,
            "",
            "Diagnose and fix each check listed above now — its evidence is already in",
            "the workspace. Remember that a fix which only changes another lane's",
            "behaviour is a no-op for these failures; if a check is genuinely not",
            "fixable here, say why in its summary item instead of leaving it out.",
        ]
    return "\n".join(lines)


def build_rebase_retry_prompt(workspace: Path, lint_note: str) -> str:
    """Build the agent prompt for the rebase chain's lint gate-retry round.

    The rebase itself has already finished — git replayed the branch on
    main and produced a tree — and only the lint gate's verdict stands
    between that tree and the push.  The recurring post-rebase shape
    (PR 26608) is a *duplicate*: the same adaptation reached the branch
    twice, once from the branch side and once from main, worded just
    differently enough that git auto-merged both hunks instead of
    flagging a conflict — leaving a repeated keyword argument or dict
    key behind.  The prompt says so explicitly: the fix is to delete ONE
    copy, not to invent a new shape (the ``gate_retry`` convention; a
    blind re-run without the gate output just reproduces the same tree).
    """
    lines = [
        "You are repairing the Python lint errors of a vLLM Ascend branch that",
        "was just rebased onto main by the main2main bot. The rebase itself is",
        "done; only the lint errors below stand between the tree and the push.",
        "",
        "Rules:",
        "- The dominant shape after a rebase: the SAME adaptation landed on both",
        "  sides (this branch and main), worded slightly differently, so git kept",
        "  both copies. A duplicate keyword argument, a repeated dict key or a",
        "  doubled import block is exactly that — delete ONE copy. Prefer the",
        "  main/upstream wording and re-apply any branch-only nuance on top of it;",
        "  NEVER keep both copies.",
        "- Make the smallest change that makes the lint output below pass.",
        "- Do not touch .github/ workflows or configuration.",
        "- Do not reformat unrelated code or add unrelated files.",
        "- Do not run git commit or git push; the harness commits and publishes.",
        "- Run `ruff check` and `ruff format` on the Python files you change when",
        "  ruff is available.",
        f"- The repository is checked out at {workspace}; edit files only there.",
        "- Every other checkout on this machine is read-only — an edit outside",
        "  the workspace is lost and makes this round look like a no-op.",
        f"- Before finishing, run `git -C {workspace} status --porcelain`; if none",
        "  of your edits are listed, you edited the wrong tree — fix that first.",
        "",
        "The ruff gate rejected the rebased tree:",
        "",
        lint_note,
    ]
    return "\n".join(lines)
