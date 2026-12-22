"""CI-config write guard: the adapter may touch exactly two .github files.

Run 35513059821: the gate's static adapter-fix rounds "fixed" failing UT by
editing .github/workflows/_e2e_nightly_single_node_560t.yaml.  The repo's
own history teaches the pattern (HEAD was "[CI] Remove singlecard_ops test
entries from nightly config"), the adapter imitated it, every downstream
check was content-blind, and GitHub rejected the push 6/6 times (the
dev-submitter PAT lacks the workflow scope) — with the scope granted it
would have shipped a silent test-deselection instead.

Second evidence, PR #20156: the adapter edited .pre-commit-config.yaml to
pass ``args: ["-shellcheck=", "-pyflakes="]`` to actionlint, disabling two
lint subprocesses that hang inside this flow's container.  A hang is an
environment problem the flow itself suppresses (``SKIP``); committed as an
upstream config change it permanently weakens the repository's own linting
for every contributor.  Tooling config is therefore guarded too.

Third evidence, PR #27574: the flow's mypy gate hit numpy 2.x stub syntax
under ``--python-version 3.10/3.11`` (an environment mismatch) and the
adapter "fixed" it by adding a repo-wide ``[mypy-numpy.*] follow_imports =
skip`` section to mypy.ini.  CI's lint image resolves numpy 1.26.4 and did
not need it; the change would have disabled numpy typing for every
contributor.  mypy.ini is guarded with a narrow, justified exception
channel for genuine new third-party stubs required by an upstream change.

Policy (user decisions 2026-09-21 and 2026-10-29, whitelist):

- every change under GUARDED_DIRS is reverted, except the two pointer files
  the flow itself must update and ship::

    .github/vllm-main-verified.commit
    .github/vllm-release-tag.commit

- every change to a file in GUARDED_FILES (the repository's own lint /
  test tooling configuration) is reverted, except a justified mypy.ini
  addition of a non-protected third-party per-module section carrying a
  ``; main2main-justification: <concrete reason>`` marker.

For .github this is deliberately broader than GitHub's own PAT
workflow-scope check (which covers only .github/workflows/): composite
actions under .github/actions/ are executed code a workflow can call —
editing them can skew test behavior AND sails past the scope check, so they
are guarded too, as is every labeler/dependabot/template file.

Three mechanical layers, none of them trusting the adapter's obedience:

1. ``snapshot``/``restore`` bracket every opencode adapter session, so a
   forbidden edit never survives long enough to be VERIFIED green by
   format/mypy/UT — a reverted cheat fails honestly on the next static run
   instead of sailing through as a false pass;
2. ``strip`` runs at both squash chokepoints (generate_final_post and
   push_to_github._force_squash) so no pushed commit can carry one;
3. push preflight aborts loudly if a committed forbidden change somehow
   still exists above the PR base.
"""

from __future__ import annotations

import difflib
import re
import subprocess
from pathlib import Path

from main2main_flow.scripts.utils.utils import run_git, ts_print

GITHUB_DIR = ".github"
MYPY_INI = "mypy.ini"
# Directories whose entire content is guarded (minus ALLOWED_PATHS).
GUARDED_DIRS = (".github",)
# Individual tooling-config files guarded in full.  These are the
# repository's own lint/test configuration: "fixing" a check by editing them
# changes what upstream CI verifies for every contributor, not just this PR.
GUARDED_FILES = (".pre-commit-config.yaml", MYPY_INI)
# The only .github paths an adaptation may ever change: flow-owned pointer
# files that must ride along with the PR.
ALLOWED_PATHS = frozenset({
    ".github/vllm-main-verified.commit",
    ".github/vllm-release-tag.commit",
})
# Where git is told to look — the guard scope as pathspecs.
GUARDED_PATHSPECS = (".github", ".pre-commit-config.yaml", MYPY_INI)

# The exception channel for mypy.ini additions: the same marker convention
# used by adapter-qa / pre_ci_check maintainability rules.  A bare or empty
# marker does not count.
_JUSTIFY_RE = re.compile(
    r"(?:;|#)\s*main2main-justification\s*:\s*(\S.*?)\s*$")
_MIN_JUSTIFICATION_LEN = 8
# Modules whose mypy behavior is CI/environment-critical; suppressing them
# in repo config would hide real breaks or recreate PR #27574.
_PROTECTED_MYPY_MODULES = ("numpy", "vllm", "vllm_ascend")
# Keys a justified mypy.ini change may touch.  Arbitrary config overrides
# (ignore_errors, disable_error_code, strict flags, ...) are not a stub-gap
# adaptation and stay blocked.
_MYPY_ALLOWED_KEYS = frozenset({
    "ignore_missing_imports",
    "follow_imports",
    "follow_imports_for_stubs",
})


def _norm(rel: str) -> str:
    rel = rel.replace("\\", "/")
    return rel[2:] if rel.startswith("./") else rel


def _guarded(rel: str) -> bool:
    rel = _norm(rel)
    if rel in ALLOWED_PATHS:
        return False
    if rel in GUARDED_FILES:
        return True
    return any(rel == d or rel.startswith(f"{d}/") for d in GUARDED_DIRS)


def _parse_mypy_sections(text: str) -> dict[str, list[str]]:
    """Return ``{section_name: [config line, ...]}`` (comments ignored).

    The key ``""`` holds config lines before the first section header; the
    global ``[mypy]`` section is kept under ``"mypy"`` and protected too.
    """
    sections: dict[str, list[str]] = {"": []}
    current = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith((";", "#")):
            continue
        m = re.fullmatch(r"\[([^\]]+)\]", line)
        if m:
            current = m.group(1).strip()
            sections.setdefault(current, [])
        else:
            sections.setdefault(current, []).append(
                re.sub(r"\s+", " ", line))
    return {name: body for name, body in sections.items()
            if name != "" or body}


def _mypy_section_protected(name: str) -> tuple[bool, str]:
    """Whether a mypy.ini section is global or targets a protected module."""
    if name == "mypy":
        return True, "global [mypy] section"
    if not name.startswith("mypy-"):
        return True, f"non per-module section [{name}]"
    module = name[len("mypy-"):].strip().strip('"').strip("'")
    root = module.split(".", 1)[0].rstrip("*").lower()
    if root in _PROTECTED_MYPY_MODULES:
        return True, f"protected module [{name}]"
    return False, ""


def _mypy_ini_change_allowed(old_text: str,
                             new_text: str) -> tuple[bool, str]:
    """Validate a justified mypy.ini edit; return ``(allowed, reason)``.

    Allowed: a new/modified narrow per-module section for a third-party
    module (ignore_missing_imports / follow_imports / follow_imports_for_stubs)
    with a ``main2main-justification:`` comment naming the concrete upstream
    need.  Blocked: any edit to ``[mypy]`` or a numpy/vllm/vllm_ascend
    section, arbitrary keys, or a change without a real justification.
    """
    old_lines, new_lines = old_text.splitlines(), new_text.splitlines()
    diff = difflib.ndiff(old_lines, new_lines)
    added = [line[2:] for line in diff if line.startswith("+ ")]
    reasons = []
    for line in added:
        m = _JUSTIFY_RE.search(line)
        if m and len(m.group(1).strip()) >= _MIN_JUSTIFICATION_LEN:
            reasons.append(m.group(1).strip())
    if not reasons:
        return False, ("missing `; main2main-justification: <concrete "
                       "reason>` comment")

    old_sections = _parse_mypy_sections(old_text)
    new_sections = _parse_mypy_sections(new_text)
    changed_sections = sorted(
        name for name in set(old_sections) | set(new_sections)
        if old_sections.get(name) != new_sections.get(name))
    for name in changed_sections:
        protected, why = _mypy_section_protected(name)
        if protected:
            return False, (f"protected mypy.ini section changed: {why}; "
                           "environment/numpy/vllm suppression belongs in "
                           "the flow, not the repository config")
        for line in new_sections.get(name, []):
            key = line.split("=", 1)[0].strip().lower()
            if key not in _MYPY_ALLOWED_KEYS:
                return False, (f"disallowed mypy.ini option {key!r} in "
                               f"[{name}]")
    return True, f"justified by: {reasons[0][:160]}"


def mypy_ini_justification(old_text: str, new_text: str) -> str:
    """Return the concrete justification reason for an allowed mypy.ini edit."""
    allowed, why = _mypy_ini_change_allowed(old_text, new_text)
    if not allowed:
        return ""
    return why.removeprefix("justified by: ")


def _git_show_bytes(root: Path, rev: str, rel: str) -> bytes | None:
    r = subprocess.run(
        ["git", "show", f"{rev}:{rel}"],
        cwd=str(root), capture_output=True)
    return r.stdout if r.returncode == 0 else None


def _guarded_snapshot(ascend_path: str | Path) -> dict[str, bytes]:
    """Read every guarded file that exists under *ascend_path*."""
    root = Path(ascend_path)
    snap: dict[str, bytes] = {}
    for dir_name in GUARDED_DIRS:
        top = root / dir_name
        if not top.is_dir():
            continue
        for path in sorted(top.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(root).as_posix()
            if _guarded(rel):
                snap[rel] = path.read_bytes()
    for file_name in GUARDED_FILES:
        path = root / file_name
        if path.is_file() and _guarded(file_name):
            snap[file_name] = path.read_bytes()
    return snap


def snapshot(ascend_path: str | Path) -> dict[str, bytes]:
    """Byte-snapshot every guarded file (tracked or not)."""
    return _guarded_snapshot(ascend_path)


def _is_justified_mypy_ini(old: bytes | None, new: bytes | None) -> bool:
    if old is None and new is None:
        return True
    if new is None:
        return False
    allowed, _ = _mypy_ini_change_allowed(
        (old or b"").decode("utf-8", "replace"),
        new.decode("utf-8", "replace"))
    return allowed


def restore(ascend_path: str | Path, snap: dict[str, bytes],
            phase: str) -> list[str]:
    """Undo every guarded change made since *snapshot*.

    Changed/deleted files are rewritten from the snapshot, files that
    appeared are removed, and the index entries of everything touched are
    dropped (adapter sessions stage with intent-to-add / git add).  Pointer
    files in ALLOWED_PATHS are never touched.  A mypy.ini edit carrying a
    valid ``main2main-justification`` marker (third-party module section
    only) is kept and logged.  Returns the touched repo-relative paths
    (empty = clean session).
    """
    root = Path(ascend_path)
    current = _guarded_snapshot(root)

    touched: set[str] = set()
    for rel, old in snap.items():
        if current.get(rel) != old:
            if rel == MYPY_INI and _is_justified_mypy_ini(old,
                                                           current.get(rel)):
                ts_print(f"[ci-guard] {phase}: allowed justified mypy.ini "
                         f"change ({mypy_ini_justification((old or b'').decode('utf-8', 'replace'), (current.get(rel) or b'').decode('utf-8', 'replace'))})")
                continue
            # Modified or deleted by the session — rewrite from the
            # snapshot (also recreates a deleted file).
            touched.add(rel)
            (root / rel).write_bytes(old)
    for rel in current:
        if rel not in snap:
            if rel == MYPY_INI and _is_justified_mypy_ini(None,
                                                           current[rel]):
                ts_print(f"[ci-guard] {phase}: allowed justified new mypy.ini "
                         f"change ({mypy_ini_justification('', current[rel].decode('utf-8', 'replace'))})")
                continue
            touched.add(rel)
            (root / rel).unlink()
    # An empty dir the adapter just created is invisible to git; leave it.

    if touched:
        rels = sorted(touched)
        subprocess.run(["git", "reset", "-q", "--", *rels],
                       cwd=str(root), capture_output=True)
        shown = ", ".join(rels[:5]) + (" —" if len(rels) > 5 else "")
        ts_print(f"[ci-guard] {phase}: reverted {len(rels)} forbidden "
                 f"CI/tooling-config edit(s) ({shown}) — only "
                 f"vllm-main-verified.commit and vllm-release-tag.commit may "
                 f"change, .github/** / .pre-commit-config.yaml are never an "
                 f"adaptation surface, and mypy.ini only accepts justified "
                 f"third-party sections; fix the task in code instead")
    return sorted(touched)


def strip(ascend_path: str | Path, phase: str) -> list[str]:
    """Revert every guarded working-tree change vs HEAD.

    The squash-chokepoint backstop: staged edits, unstaged edits and
    untracked files in the guard scope (minus the allowed pointer files) are
    all removed so the following ``git add -A`` + commit cannot pick them
    up.  A justified mypy.ini edit is preserved and logged.
    """
    root = Path(ascend_path)
    changed = [p for p in
               run_git(ascend_path, "diff", "--name-only", "HEAD", "--",
                       *GUARDED_PATHSPECS).split() if p]
    untracked = [p for p in
                 run_git(ascend_path, "ls-files", "--others",
                         "--exclude-standard", "--",
                         *GUARDED_PATHSPECS).split() if p]
    paths = sorted(p for p in set(changed) | set(untracked) if _guarded(p))
    if not paths:
        return []
    in_head = {p for p in
               run_git(ascend_path, "ls-tree", "-r", "--name-only", "HEAD",
                       "--", *GUARDED_PATHSPECS).split() if p}
    to_revert: list[str] = []
    for p in paths:
        if p == MYPY_INI:
            old = _git_show_bytes(root, "HEAD", p)
            cur_path = root / p
            new = cur_path.read_bytes() if cur_path.is_file() else None
            if _is_justified_mypy_ini(old, new):
                ts_print(f"[ci-guard] {phase}: kept justified mypy.ini "
                         f"change ({mypy_ini_justification((old or b'').decode('utf-8', 'replace'), (new or b'').decode('utf-8', 'replace'))})")
                continue
        to_revert.append(p)
    tracked = [p for p in to_revert if p in in_head]
    if tracked:
        run_git(ascend_path, "checkout", "HEAD", "--", *tracked)
    for p in to_revert:
        if p not in in_head:
            (root / p).unlink(missing_ok=True)
    if to_revert:
        ts_print(f"[ci-guard] {phase}: stripped {len(to_revert)} forbidden "
                 f"CI/tooling-config change(s) ({', '.join(to_revert[:5])}"
                 f"{' —' if len(to_revert) > 5 else ''}) before committing — "
                 f"only vllm-main-verified.commit and vllm-release-tag.commit "
                 f"may change, .github/** / .pre-commit-config.yaml are never "
                 f"an adaptation surface, and mypy.ini only accepts justified "
                 f"third-party sections")
    return to_revert


def committed_violations(ascend_path: str | Path, base_ref: str) -> list[str]:
    """Guarded paths changed by commits above *base_ref* (justified mypy.ini
    edits excepted)."""
    root = Path(ascend_path)
    changed = [p for p in
               run_git(ascend_path, "diff", "--name-only",
                       f"{base_ref}..HEAD", "--",
                       *GUARDED_PATHSPECS).split() if p]
    violations: list[str] = []
    for p in sorted(p for p in changed if _guarded(p)):
        if p == MYPY_INI:
            old = _git_show_bytes(root, base_ref, p)
            new = _git_show_bytes(root, "HEAD", p)
            if _is_justified_mypy_ini(old, new):
                ts_print(f"[ci-guard] preflight: kept justified mypy.ini "
                         f"change ({mypy_ini_justification((old or b'').decode('utf-8', 'replace'), (new or b'').decode('utf-8', 'replace'))})")
                continue
        violations.append(p)
    return violations


def justified_changes(ascend_path: str | Path,
                      base_ref: str) -> list[tuple[str, str]]:
    """Return ``[(path, reason)]`` for justified guarded edits above base.

    Used by the PR-description builder to surface an audit note for any
    mypy.ini exception that survived the guard.
    """
    root = Path(ascend_path)
    changed = [p for p in
               run_git(ascend_path, "diff", "--name-only",
                       base_ref, "--",
                       *GUARDED_PATHSPECS).split() if p]
    out: list[tuple[str, str]] = []
    for p in sorted(p for p in changed if _guarded(p)):
        if p != MYPY_INI:
            continue
        old = _git_show_bytes(root, base_ref, p)
        cur = root / p
        new = cur.read_bytes() if cur.is_file() else None
        if _is_justified_mypy_ini(old, new):
            reason = mypy_ini_justification(
                (old or b"").decode("utf-8", "replace"),
                (new or b"").decode("utf-8", "replace"))
            out.append((p, reason))
    return out
