"""Security-shape check: the CI CodeQL gate's blocking shapes, locally.

vllm-ascend's PR CI carries a CodeQL gate (``codeql_gate.py``) that fails the
check on any alert NEW relative to the base branch — a deterministic code
finding, never an environment defect.  PR 26608 was the first main2main PR it
blocked: the adapter's new test bound its socket to ``''`` (all interfaces),
the log matched no pytest and no mypy signature, and the failure only
surfaced after the push (the maintenance chains learned to repair the shape
afterwards — commit eeb94d4; this check exists so the next one never ships).

This is NOT CodeQL.  It is a milliseconds AST scan of the ADDED lines for
the literal shapes of the rules the gate has actually blocked, aligned with
``codeql_gate.py``'s semantics at every divergence point (verified against
the script's own docstring):

* "only new findings block" -> only ADDED lines are flagged;
* the gate's exclusion key is ``(rule id, file path)`` — deliberately
  line-INDEPENDENT, so a pre-existing alert whose line moved is not
  re-reported, at the price of not flagging a second instance of the same
  rule in the same file -> a shape the same file already carries OUTSIDE
  the added lines exempts the whole file for that rule (the base's
  open-alert list, unreadable offline, is approximated by the file's
  pre-existing region);
* CodeQL's native suppression is an inline ``# codeql[<rule>]`` comment
  (the alert is never generated) -> suppressed lines are skipped here too,
  so an adapter that follows the fix prompt's suppression guidance is not
  re-flagged by this very check.

Data-flow shapes (a host assigned from a variable elsewhere) stay out of
scope on purpose: a false positive costs an adapter-fix round, and the CI
gate remains the judge for everything this check cannot see.  The rule set
extends only when the CI gate actually reports a new query.

``MAIN2MAIN_SECURITY_SHAPES=0`` disables the check in both lanes (per-step
pre_ci and the final quality gate).
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

# The one query the CI gate has blocked on so far (PR 26608).  The rule id
# doubles as the suppression key: CodeQL's inline annotation names it
# exactly ('# codeql[py/bind-socket-all-network-interfaces]').
RULE_BIND_ALL_INTERFACES = "py/bind-socket-all-network-interfaces"

_ALL_INTERFACES_HOSTS = frozenset({"", "0.0.0.0", "::"})
_SUPPRESSION_MARK = "# codeql["


def security_shapes_enabled() -> bool:
    """Whether the check runs.  ``MAIN2MAIN_SECURITY_SHAPES=0`` disables."""
    return os.environ.get(
        "MAIN2MAIN_SECURITY_SHAPES", "1").lower() not in (
            "0", "false", "no", "off")


def _literal_host(node: ast.AST) -> str | None:
    """The literal a node holds, if it is an all-interfaces host string."""
    if (isinstance(node, ast.Constant) and isinstance(node.value, str)
            and node.value in _ALL_INTERFACES_HOSTS):
        return node.value
    return None


def _bind_all_interfaces_calls(source: str) -> list[tuple[str, int, int, str]]:
    """``(rule, start, end, host)`` for every ``.bind(<all interfaces>)``.

    Literal shapes only: ``sock.bind(('0.0.0.0', port))`` (first tuple/list
    element) and ``sock.bind('::')`` (bare string).  A host from a variable
    is data flow — CodeQL's job, not this check's; chasing it here buys
    false positives at adapter-fix-round prices.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    hits: list[tuple[str, int, int, str]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "bind"
                and node.args):
            continue
        target = node.args[0]
        host = _literal_host(target)
        if host is None and isinstance(target, (ast.Tuple, ast.List)) \
                and target.elts:
            host = _literal_host(target.elts[0])
        if host is not None:
            hits.append((RULE_BIND_ALL_INTERFACES, node.lineno,
                         node.end_lineno or node.lineno, host))
    return hits


def _suppressed(source_lines: list[str], start: int, end: int) -> bool:
    """CodeQL's inline ``# codeql[...]`` on the call's line(s) or the one above."""
    for line_no in range(max(start - 1, 1), end + 1):
        if line_no - 1 < len(source_lines) \
                and _SUPPRESSION_MARK in source_lines[line_no - 1]:
            return True
    return False


def check_security_shapes(repo: Path,
                          added_lines: list[dict]) -> dict:
    """Scan the added lines for the CI CodeQL gate's blocking literal shapes.

    ``added_lines`` is pre_ci_check's ``-U0`` diff parse (``file`` /
    ``line_no`` / ``text``).  Returns the standard check dict; violations are
    self-describing (rule id, location, the concrete fix) so the fix-mode
    adapter — which works from these strings alone — needs no other context.
    """
    if not security_shapes_enabled():
        return {"violations": [], "skipped": True,
                "detail": "security-shape check disabled "
                          "(MAIN2MAIN_SECURITY_SHAPES=0)"}

    added_by_file: dict[str, set[int]] = {}
    for entry in added_lines:
        path = entry.get("file", "")
        if not path.endswith(".py"):
            continue
        try:
            added_by_file.setdefault(path, set()).add(int(entry["line_no"]))
        except (KeyError, ValueError):
            continue

    violations: list[str] = []
    exempt = 0
    unreadable = 0
    for path, added in added_by_file.items():
        try:
            source_lines = (repo / path).read_text(
                encoding="utf-8").splitlines()
        except (OSError, UnicodeDecodeError):
            # The CI gate still analyzes the tree; record the gap in the
            # detail instead of silently certifying — or crashing the step.
            unreadable += 1
            continue
        hits = _bind_all_interfaces_calls("\n".join(source_lines))
        if not hits:
            continue
        # CI's exclusion key is (rule, file) — line-INDEPENDENT: a shape the
        # base already carries exempts the file for the rule, at the price
        # of not flagging a second instance of the same rule in the same
        # file (codeql_gate's own documented trade-off).  "The base already
        # carries it" is approximated by a hit whose whole line range sits
        # OUTSIDE the added lines.
        pre_existing_rules = {
            rule for rule, start, end, _host in hits
            if not any(ln in added for ln in range(start, end + 1))
        }
        if pre_existing_rules:
            exempt += 1
        for rule, start, end, host in hits:
            if rule in pre_existing_rules:
                continue
            if not any(ln in added for ln in range(start, end + 1)):
                continue
            if _suppressed(source_lines, start, end):
                continue
            snippet = (source_lines[start - 1].strip()
                       if start <= len(source_lines) else "")
            violations.append(
                f"{rule} at {path}:{start}: `{snippet}` binds all "
                f"interfaces ({host!r}); bind to a specific interface "
                "('127.0.0.1' for loopback), or suppress with "
                f"'# codeql[{rule}]' plus a concrete justification if the "
                "shape is genuinely required"
            )

    detail = (f"{len(violations)} new security-shape violation(s) in added "
              f"lines" if violations else
              "no CI-CodeQL blocking shape in the added lines")
    if exempt:
        detail += (f" ({exempt} file(s) exempt: the same shape "
                   f"pre-exists there)")
    if unreadable:
        detail += (f" ({unreadable} added-lines file(s) unreadable, "
                   f"unchecked)")
    return {"violations": violations, "detail": detail}


def gate_security_shapes(repo: Path) -> dict:
    """Convenience wrapper for the final gate: diff + check in one call.

    The lazy import keeps this module importable from pre_ci_check (which
    imports it at module load) without a cycle.
    """
    from main2main_flow.scripts.utils.pre_ci_check import _get_added_lines
    try:
        added = _get_added_lines(repo)
    except Exception as exc:  # noqa: BLE001 — a git failure must not fail the gate
        return {"violations": [], "skipped": True,
                "detail": f"security-shape scan could not run: {exc}"}
    return check_security_shapes(repo, added)
