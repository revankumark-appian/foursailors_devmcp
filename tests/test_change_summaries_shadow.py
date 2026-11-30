"""Change summaries and intent matching inside the orchestrator (Phase 3, SHADOW MODE).

With PICKER_V2_EVIDENCE on, the evidence step also reads the pending objects'
definitions, builds a ChangeSummary for each and scores the ticket text against
them. All of it is recorded and none of it changes which objects are picked.
"""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from diff_fixtures import REGION_FIELD, diff_hub, diff_world, project_fields, project_record_type
from evidence_support import ADMIN, APP, ENV, config, dt
from picker_ledger import Ledger
from picking_support import (
    PROJECT, PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, PT_REVAN_TEST, PT_REVC, PT_TESTTT, TASK,
    make_payload, make_report, mutating_dev_calls,
)

T1 = dt("2026-11-24T12:00:00Z")
BASELINE = dt("2026-11-20T00:00:00Z")
TERRITORY_TICKET = ["Sales managers need to see which territory each project belongs to."]


@pytest.fixture
def env(monkeypatch, tmp_path):
    world = diff_world()
    hub = diff_hub(world)
    db = tmp_path / "state" / "picker.db"
    tmp_root = tmp_path / "picker-tmp"
    tmp_root.mkdir()
    monkeypatch.setattr(a.hub, "call", hub.call)
    monkeypatch.setattr(a, "PICKER_DB_PATH", str(db))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=BASELINE))
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", True)
    monkeypatch.setattr(a, "PICKER_TMP_DIR", str(tmp_root))
    monkeypatch.setattr(a, "_utcnow", lambda: T1)
    return type("Env", (), {"world": world, "hub": hub, "db": db, "tmp_root": tmp_root, "mp": monkeypatch})


def ship(env, uuid, token, at="2026-11-24T13:00:00Z"):
    Ledger(env.db).record_shipped(APP, ENV, uuid, token, shipped_at=dt(at))


def add_region(env):
    """Project v7: the same as v6 plus a `region` field (the developer's change)."""
    fields = project_fields("name1") + [
        {"uuid": REGION_FIELD, "fieldName": "region", "fieldType": "TEXT", "displayName": "Sales Region"}]
    body = {**project_record_type("6"), "fields": fields}
    env.world.define(PROJECT, "7", body)
    env.world.define(PROJECT, None, body)
    env.world.save(PROJECT, "7", ADMIN, "2026-11-24T10:00:00+00:00")


async def run(env, comments=None, *, dry_run=True, flag=True, objects=("Project",), **meta):
    env.mp.setattr(a, "PICKER_V2_EVIDENCE", flag)
    report = make_report()
    payload = make_payload(comments or TERRITORY_TICKET, objects=list(objects), **meta)
    payload.timestamp = T1
    await a.PackagingWorkflow(env.hub).run(payload, report, dry_run=dry_run)
    return report


def step(report, name="evidence_shadow"):
    return next((s for s in report.steps if s.name == name), None)


def picks(report):
    return [s.model_dump() for s in report.selected]


def summaries(report):
    data = step(report).data["change_summaries"]
    return {s["uuid"]: s for s in data["summaries"]}


def intent(report):
    return {c["uuid"]: c for c in step(report).data["intent"]["candidates"]}


# --------------------------------------------------------------------------- #
# What is recorded
# --------------------------------------------------------------------------- #
async def test_every_pending_object_gets_a_summary_in_the_step_data(env):
    report = await run(env)
    data = step(report).data
    assert data["change_summaries"]["count"] == 5 and "change_summaries_error" not in data
    assert set(summaries(report)) == {PT_INTERFACE1, PT_REVC, PT_REV, PT_REVAN_TEST, PT_TESTTT}
    for s in summaries(report).values():
        assert set(s) >= {"added_terms", "removed_terms", "referenced_identifiers", "is_new", "is_breaking",
                          "version_range", "summary_text"}
    # nothing was shipped, so each object is new and previewed
    assert all(s["is_new"] for s in summaries(report).values())
    assert summaries(report)[PT_REV]["summary_text"] == "new Text constant"


async def test_the_report_summary_lists_summaries_and_intent_compactly(env):
    report = await run(env)
    ev = report.evidence
    assert {s["name"] for s in ev["summaries"]} == {"PT_interface1", "PT_revc", "PT_rev", "PT_revan_test", "PT_testtt"}
    assert all(set(s) == {"name", "type", "scope", "is_new", "is_breaking", "text"} for s in ev["summaries"])
    assert {c["name"] for c in ev["intent"]} >= {"PT_interface1"} and "summaries_error" not in ev


async def test_the_summaries_follow_the_ledgers_previous_version(env):
    ship(env, PROJECT, "5")
    add_region(env)
    report = await run(env)
    s = summaries(report)[PROJECT]
    # v7 is this ticket's save; v6 (the rename and the relationship) is not, so it is summarised apart.
    assert s["scope"] == "mine" and s["version_range"] == {"from": "6", "to": "7"}
    assert not s["is_new"] and not s["is_breaking"]
    assert "region" in s["added_terms"] and "Sales Region" in s["added_terms"]
    assert s["summary_text"] == 'added field "region" ("Sales Region")'
    other = {f["uuid"]: f for f in step(report).data["change_summaries"]["foreign"]}[PROJECT]
    assert other["scope"] == "foreign" and other["version_range"] == {"from": "5", "to": "6"}
    assert 'renamed field "name" to "name1"' in other["summary_text"]
    assert step(report).data["change_summaries"]["basis"][PROJECT] == "attributed"


async def test_descriptions_come_from_the_inventory_and_stay_out_of_the_report_json(env):
    report = await run(env)
    assert report._descriptions[PT_DASHBOARD].startswith("Summary dashboard")
    assert "descriptions" not in report.model_dump_json()
    inv = step(report, "resolve_application").data["inventory"]
    assert all(set(item) == {"uuid", "name", "type"} for item in inv)          # inventory entries are unchanged


# --------------------------------------------------------------------------- #
# Scenarios (plan v2.1, section 3.6)
# --------------------------------------------------------------------------- #
async def test_scenario_1_additive_field_and_a_ticket_in_the_users_words(env):
    ship(env, PROJECT, "5")
    add_region(env)
    report = await run(env)
    project = intent(report)[PROJECT]
    assert project["pending"] and project["matched"] and project["has_change_evidence"]
    assert "territory" in project["matched_terms"]
    assert any("territory" in e and "synonym" in e for e in project["evidence_strings"])
    assert intent(report)[PROJECT]["text_score"] >= 0.5


async def test_scenario_5_a_developer_changed_an_object_the_ticket_does_not_explain(env):
    ship(env, PROJECT, "5")
    add_region(env)
    report = await run(env)
    by = intent(report)
    unexplained = [u for u in (PT_INTERFACE1, PT_REVC, PT_REV, PT_REVAN_TEST, PT_TESTTT)]
    for uuid in unexplained:
        assert by[uuid]["pending"] is True and by[uuid]["matched"] is False
        assert by[uuid]["matched_terms"] == [] and by[uuid]["evidence_strings"] == []
        assert uuid in summaries(report)                     # still summarised, so a reviewer can see what it is


async def test_scenario_6_the_ticket_names_an_object_that_has_not_changed_since_the_last_ship(env):
    ship(env, PROJECT, "5")
    ship(env, PT_DASHBOARD, "2")
    add_region(env)
    report = await run(env, ["The territory is missing on Project. The PT_Dashboard title is fine, leave it alone."])
    dash = intent(report)[PT_DASHBOARD]
    assert dash["pending"] is False and dash["named_in_ticket"] is True
    assert dash["has_change_evidence"] is False and dash["strong"] is False
    assert PT_DASHBOARD not in summaries(report)             # nothing changed, so there is nothing to summarise
    assert intent(report)[PROJECT]["has_change_evidence"] is True


# --------------------------------------------------------------------------- #
# Shadow mode: picks never change
# --------------------------------------------------------------------------- #
async def test_dry_run_picks_are_identical_with_the_flag_on_and_off(env):
    ship(env, PROJECT, "5")
    add_region(env)
    off = await run(env, flag=False)
    on = await run(env, flag=True)
    assert picks(on) == picks(off) and on.seeds == off.seeds and on.unresolved == off.unresolved
    assert step(off) is None and step(on).data["change_summaries"]["count"] >= 1


async def test_inferred_picks_are_identical_with_the_flag_on_and_off(env):
    ticket = ["I changed the Project record type by adding a region field."]
    off = await run(env, ticket, flag=False, objects=())
    on = await run(env, ticket, flag=True, objects=())
    assert {s.uuid for s in on.selected} >= {PROJECT} and picks(on) == picks(off)


async def test_real_run_package_contents_are_identical_with_the_flag_on_and_off(env):
    ship(env, PROJECT, "5")
    add_region(env)
    await run(env, dry_run=False, flag=False)
    created_off = env.hub.args_for("addPackageObjects")[-1]["objects"]
    on = await run(env, dry_run=False, flag=True)
    assert env.hub.args_for("addPackageObjects")[-1]["objects"] == created_off
    assert on.state == "succeeded" and step(on).data["change_summaries"]["count"] >= 1


async def test_pending_objects_that_the_ticket_matches_are_still_not_added_to_the_picks(env):
    ship(env, PROJECT, "5")
    add_region(env)
    report = await run(env, ["Add a subtitle to PT_interface1 for the Project screen"], objects=("Project",))
    assert intent(report)[PT_INTERFACE1]["matched"] is True
    assert PT_INTERFACE1 not in {s.uuid for s in report.selected}


async def test_flag_off_reads_no_definitions(env):
    await run(env, flag=False)
    assert env.world.getter_calls == []


# --------------------------------------------------------------------------- #
# Read-only, sequential, clean
# --------------------------------------------------------------------------- #
async def test_dry_run_reads_definitions_but_changes_and_writes_nothing(env):
    report = await run(env)
    assert env.world.getter_calls                                               # definitions were read
    assert mutating_dev_calls(env.hub) == [] and not env.db.exists()
    assert step(report).data["ledger_writes"] == []


async def test_all_calls_are_sequential(env):
    await run(env)
    assert env.hub.max_in_flight == 1


async def test_the_per_run_temp_dir_is_removed_even_though_files_were_written(env):
    ship(env, PROJECT, "5")
    add_region(env)
    await run(env)
    assert any(tool in ("getInterface", "getExpressionRule") for tool, _ in env.world.getter_calls)
    assert list(env.tmp_root.iterdir()) == []


async def test_the_per_run_temp_dir_is_removed_when_summaries_fail(env):
    env.hub.responses["getInterface"] = AssertionError("boom")
    report = await run(env)
    assert "change_summaries_error" in step(report).data and list(env.tmp_root.iterdir()) == []


async def test_the_object_limit_is_applied_and_reported(env):
    env.mp.setattr(a, "PICKER_SUMMARY_MAX_OBJECTS", 2)
    report = await run(env)
    data = step(report).data["change_summaries"]
    assert data["count"] == 2 and len(data["skipped"]) == 3
    assert all("over the 2 object limit" in s["reason"] for s in data["skipped"])


# --------------------------------------------------------------------------- #
# Failures stay inside the shadow
# --------------------------------------------------------------------------- #
async def test_an_unreadable_definition_becomes_an_unavailable_summary_and_the_rest_survive(env):
    env.hub.responses["getConstant"] = McpToolError("Internal server error", server=a.DEV_MCP, tool="getConstant")
    report = await run(env)
    s = summaries(report)
    assert s[PT_REV]["status"] == "unavailable" and s[PT_REV]["is_breaking"] is True
    assert s[PT_TESTTT]["status"] == "ok" and step(report).status in ("ok", "warning")
    assert report.state == "succeeded"


async def test_a_plain_text_getter_answer_is_handled(env):
    env.hub.responses["getProcessModel"] = "Error: process model is locked"
    report = await run(env)
    assert summaries(report)[PT_TESTTT]["status"] == "unavailable"


async def test_a_failure_in_the_summary_stage_keeps_the_rest_of_the_evidence(env):
    env.hub.responses["getInterface"] = AssertionError("unexpected")
    clean = await run(env, flag=False)
    report = await run(env)
    data = step(report).data
    assert data["change_summaries"] is None and data["intent"] is None
    assert data["change_summaries_error"].startswith("AssertionError")
    assert data["pending"]["pending_count"] == 5 and data["attribution"]["mode"]       # earlier evidence is intact
    assert report.evidence["summaries_error"].startswith("AssertionError")
    assert report.state == "succeeded" and picks(report) == picks(clean)


async def test_a_guard_violation_during_summaries_is_not_swallowed(env):
    env.hub.responses["getInterface"] = a.DryRunViolation("tried to write")
    with pytest.raises(a.DryRunViolation):
        await run(env)
