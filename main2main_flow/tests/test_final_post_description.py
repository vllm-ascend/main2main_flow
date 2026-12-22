"""PR description parsing: strip interface-assessment JSON evidence.

PR #27574's auto-generated body concatenated the fenced
``interface-assessment`` JSON block from step_summary.md into the Change
table cell (the pretty-printed JSON is indented, so the old continuation-line
parser swallowed every line).  It also repeated the same file list across
step rows because attribution never excluded already-seen files.
"""
from main2main_flow import flow as flow_mod


def test_parse_step_summary_entry_strips_interface_assessment_fence() -> None:
    summary = (
        "- step-2: Adapted — `vllm_ascend/a.py`\n"
        "  Upstream source: [a77e54fa](https://github.com/vllm-project/vllm/commit/a77e54fa)\n"
        "  Cause: upstream changed the RMSNorm contract.\n"
        "  Change: forwarded enforce_enable under a version guard.\n"
        "  ```interface-assessment\n"
        "  {\n"
        '    "report_sha256": "a5870f3d",\n'
        '    "step_id": "step-2",\n'
        '    "items": [{"root_cause_id": "deadbeef", "decision": "adapted"}]\n'
        "  }\n"
        "  ```\n"
        "## Upstream commit dispositions\n"
        "- a77e54fa — adapted\n"
    )
    entry = flow_mod._parse_step_summary_entry(
        summary, "step-2", "https://github.com/vllm-project/vllm/commit")
    assert entry["is_noop"] is False
    assert entry["cause"] == "upstream changed the RMSNorm contract."
    assert entry["change"] == "forwarded enforce_enable under a version guard."
    assert "report_sha256" not in entry["change"]
    assert "root_cause_id" not in entry["change"]
    assert entry["upstream_links"] == [
        "[a77e54fa](https://github.com/vllm-project/vllm/commit/a77e54fa)"]


def test_parse_step_summary_entry_stops_at_heading_without_fence() -> None:
    summary = (
        "- step-3: Adapted — `tests/ut/test_x.py`\n"
        "  Cause: upstream added a new field.\n"
        "  Change: supplied the field in the fixture.\n"
        "## Upstream commit dispositions\n"
        "- d265641e — fixture updated\n"
    )
    entry = flow_mod._parse_step_summary_entry(
        summary, "step-3", "https://github.com/vllm-project/vllm/commit")
    assert entry["change"] == "supplied the field in the fixture."
    assert entry["cause"] == "upstream added a new field."
    assert "fixture updated" not in entry["change"]


def test_clean_summary_prose_drops_inline_json_evidence() -> None:
    raw = ('guarded the call. "report_sha256": "abc", "items": [1]')
    assert flow_mod._clean_summary_prose(raw) == "guarded the call."
    assert "|" in flow_mod._escape_table_cell("a | b")
    assert flow_mod._escape_table_cell("a | b") == r"a \| b"


def test_clean_summary_prose_truncates_giant_cells() -> None:
    text = "x" * 5000
    cleaned = flow_mod._clean_summary_prose(text)
    assert len(cleaned) <= 2000
    assert cleaned.endswith("…")


def test_dedupe_step_files_prefers_new_files() -> None:
    assert flow_mod._dedupe_step_files(["a.py", "b.py"], {"a.py"}) == ["b.py"]
    # All already attributed: keep the row's own list rather than blanking it.
    assert flow_mod._dedupe_step_files(["a.py"], {"a.py"}) == ["a.py"]
    assert flow_mod._dedupe_step_files([], {"a.py"}) == []


def test_parse_unattributed_entries_strips_fenced_evidence() -> None:
    f = flow_mod.Main2MainFlow()
    text = (
        "- unattributed-1: Adapted — `vllm_ascend/b.py`\n"
        "  Upstream source: [abc1234](https://github.com/vllm-project/vllm/commit/abc1234)\n"
        "  Cause: upstream moved a module.\n"
        "  Change: updated the import.\n"
        "  ```interface-assessment\n"
        "  {\n"
        '    "root_cause_id": "deadbeef",\n'
        '    "items": []\n'
        "  }\n"
        "  ```\n"
    )
    items = f._parse_unattributed_entries(text)
    assert len(items) == 1
    assert items[0]["files"] == ["vllm_ascend/b.py"]
    assert items[0]["change"] == "updated the import."
    assert "root_cause_id" not in items[0]["change"]
