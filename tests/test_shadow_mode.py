"""SHADOW MODE (PICKER_V2_EVIDENCE): evidence is computed next to today's picking
and recorded, and never changes which objects are picked.

The central check is equality: the same ticket, run with the flag off and on,
must select exactly the same objects. Dry runs must write nothing to the ledger.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from appian_mcp_client import McpTimeoutError, McpToolError
from evidence_support import (
    ADMIN, APP, DEV, ENV, OTHER, World, config, dt, evidence_hub, pt_world, ver,
)
from picker_ledger import Ledger
from picking_support import (
    PROJECT, PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, PT_REVAN_TEST, PT_REVC, PT_TESTTT, TASK,
    make_payload, make_report, mutating_dev_calls,
)

TICKET = ["I changed the Project record type by adding a region field."]
T1 = dt("2026-11-24T12:00:00Z")
BASELINE = dt("2026-11-20T00:00:00Z")
TODAYS_PICKS = {PROJECT, PT_PROJECTLIST, PT_DASHBOARD, TASK}
PENDING = {PT_INTERFACE1, PT_REVC, PT_REV, PT_REVAN_TEST, PT_TESTTT}


@pytest.fixture
def env(monkeypatch, tmp_path):
    world = pt_world()
    hub = evidence_hub(world)
    db = tmp_path / "state" / "picker.db"
    monkeypatch.setattr(a.hub, "call", hub.call)
    monkeypatch.setattr(a, "PICKER_DB_PATH", str(db))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=BASELINE))
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", True)
    monkeypatch.setattr(a, "_utcnow", lambda: T1)
    return type("Env", (), {"world": world, "hub": hub, "db": db, "mp": monkeypatch})


def payload(**meta):
    p = make_payload(TICKET, **meta)
    p.timestamp = T1
    return p


async def run(env, *, dry_run=True, flag=True, **meta):
    env.mp.setattr(a, "PICKER_V2_EVIDENCE", flag)
    report = make_report()
    await a.PackagingWorkflow(env.hub).run(payload(**meta), report, dry_run=dry_run)
    return report


def step(report, name):
    return next((s for s in report.steps if s.name == name), None)


def picks(report):
    return [s.model_dump() for s in report.selected]


# --------------------------------------------------------------------------- #
# The flag
# --------------------------------------------------------------------------- #
async def test_flag_off_adds_nothing_and_touches_no_evidence_tool(env):
    report = await run(env, flag=False)
    assert step(report, "evidence_shadow") is None and report.evidence is None
    assert "listObjects" not in env.hub.tools() and "listObjectVersions" not in env.hub.tools()
    assert not env.db.exists()
    assert [s.name for s in report.steps] == [
        "read_ticket", "resolve_application", "infer_objects_from_text",
        "expand_dependencies", "validate_objects", "create_package", "check_target_env",
    ]


def test_the_flag_defaults_to_off():
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    clean = {k: v for k, v in os.environ.items() if k != "PICKER_V2_EVIDENCE"}
    out = subprocess.run([sys.executable, "-c", "import appian_webhook_server as a; print(a.PICKER_V2_EVIDENCE)"],
                         cwd=root, env=clean, capture_output=True, text=True, timeout=60)
    assert out.stdout.strip().splitlines()[-1] == "False"
    on = subprocess.run([sys.executable, "-c", "import appian_webhook_server as a; print(a.PICKER_V2_EVIDENCE)"],
                        cwd=root, env={**clean, "PICKER_V2_EVIDENCE": "true"}, capture_output=True, text=True, timeout=60)
    assert on.stdout.strip().splitlines()[-1] == "True"


# --------------------------------------------------------------------------- #
# Picks never change
# --------------------------------------------------------------------------- #
async def test_dry_run_picks_are_identical_with_the_flag_on_and_off(env):
    off = await run(env, flag=False)
    on = await run(env, flag=True)
    assert {s.uuid for s in on.selected} == TODAYS_PICKS
    assert picks(on) == picks(off)
    assert on.seeds == off.seeds and on.unresolved == off.unresolved


async def test_real_run_picks_and_package_are_identical_with_the_flag_on_and_off(env):
    off = await run(env, dry_run=False, flag=False)
    created_off = env.hub.args_for("addPackageObjects")[-1]["objects"]
    on = await run(env, dry_run=False, flag=True)
    created_on = env.hub.args_for("addPackageObjects")[-1]["objects"]
    assert picks(on) == picks(off) and created_on == created_off


async def test_evidence_pending_objects_are_not_added_to_the_picks(env):
    report = await run(env)
    assert PENDING.isdisjoint({s.uuid for s in report.selected})        # pending, but today's picking ignores them
    assert report.evidence["pending_not_picked"]


async def test_evidence_runs_between_expansion_and_validation(env):
    report = await run(env)
    names = [s.name for s in report.steps]
    assert names.index("expand_dependencies") < names.index("evidence_shadow") < names.index("validate_objects")


# --------------------------------------------------------------------------- #
# What is recorded
# --------------------------------------------------------------------------- #
async def test_step_data_and_report_summary_describe_pending_attribution_and_comparison(env):
    report = await run(env, assignee="alice@jira")
    st = step(report, "evidence_shadow")
    assert st.data["shadow"] is True and st.data["dry_run"] is True and st.data["ledger_writes"] == []
    assert {o["uuid"] for o in st.data["pending"]["pending"]} == PENDING
    assert st.data["attribution"]["mode"] == "window_only"
    assert "1 distinct non-system user" in st.data["attribution"]["mode_reason"]
    cmp = st.data["comparison"]
    assert {o["uuid"] for o in cmp["picked_not_pending"]} == TODAYS_PICKS      # none of today's picks changed lately
    assert {o["uuid"] for o in cmp["pending_not_picked"]} == PENDING
    assert st.data["calls"]["listObjects"] >= 1
    assert "shadow mode (picks unchanged)" in st.detail

    ev = report.evidence
    assert ev["shadow"] is True and ev["mode"] == "window_only"
    assert set(ev["pending"]) == {"PT_interface1", "PT_revc", "PT_rev", "PT_revan_test", "PT_testtt"}
    assert set(ev["picked_not_pending"]) == {"Project", "PT_ProjectList", "Task", "PT_Dashboard"}
    assert ev["baseline"] == "2026-11-20T00:00:00+00:00"
    assert "draft_not_shipped" in ev["warnings"]


async def test_multi_user_attribution_is_recorded_when_the_developer_is_mapped(env):
    # Everything in Project Tracker was saved by admin.user: one user, so window_only.
    report = await run(env, assignee="alice@jira")
    assert step(report, "evidence_shadow").data["attribution"]["mode"] == "window_only"

    # Two more people save: now saves can be told apart by user.
    env.world.save(PT_INTERFACE1, "4", OTHER, "2026-11-24T11:00:00+00:00")
    env.world.save(PT_REVC, "7", DEV, "2026-11-24T11:30:00+00:00")
    report = await run(env, assignee="alice@jira")
    attr = step(report, "evidence_shadow").data["attribution"]
    assert attr["mode"] == "user_and_window" and attr["developers"] == [{"jira": "alice@jira", "appian": DEV}]
    counts = {o["uuid"]: o["counts"] for o in attr["objects"]}
    assert counts[PT_REVC].get("mine") == 1 and counts[PT_INTERFACE1].get("foreign", 0) >= 1


async def test_the_in_progress_snapshot_is_used_for_the_changed_set(env):
    client = TestClient(a.app)
    resp = client.post("/webhook/jira", json={
        "ticket_id": "APP-4242", "status": "In Progress",
        "metadata": {"target_env": ENV, "application_name": "Project Tracker", "assignee": "alice@jira"}})
    assert resp.json()["snapshot"]["status"] == "stored"
    env.world.save(PT_INTERFACE1, "4", ADMIN, "2026-11-24T11:00:00+00:00")
    report = await run(env, assignee="alice@jira")
    attr = step(report, "evidence_shadow").data["attribution"]
    assert attr["changed_set"]["source"] == "snapshot" and attr["changed_set"]["changed_objects"] == 1
    assert attr["window"]["start_source"] == "in_progress_event"


# --------------------------------------------------------------------------- #
# Dry runs write nothing
# --------------------------------------------------------------------------- #
async def test_dry_run_creates_no_ledger_file(env):
    await run(env)
    assert not env.db.exists() and not env.db.parent.exists()


async def test_dry_run_leaves_an_existing_ledger_unchanged(env):
    seed = Ledger(env.db)
    seed.set_baseline(APP, ENV, dt("2026-11-19T00:00:00Z"))
    seed.record_in_progress("APP-9", APP, assignee=None, appian_user=None, developers=[],
                            started_at=dt("2026-11-24T09:00:00Z"))
    before = (env.db.read_bytes(), env.db.stat().st_mtime_ns, seed.table_counts())
    report = await run(env)
    assert step(report, "evidence_shadow").data["pending"]["baseline_source"] == "ledger"
    assert (env.db.read_bytes(), env.db.stat().st_mtime_ns, Ledger(env.db).table_counts()) == before


async def test_dry_run_calls_only_read_tools(env):
    await run(env)
    assert mutating_dev_calls(env.hub) == []
    assert env.hub.max_in_flight == 1


async def test_http_dry_run_shows_the_evidence_and_writes_nothing(env):
    client = TestClient(a.app)
    resp = client.post("/webhook/jira?sync=true&dry_run=true", json={
        "ticket_id": "APP-4243", "status": "Ready for Test", "timestamp": "2026-11-24T12:00:00Z",
        "metadata": {"target_env": ENV, "application_name": "Project Tracker", "comments": TICKET}})
    assert resp.status_code == 200
    run_json = resp.json()["run"]
    assert run_json["dry_run"] is True and run_json["package_uuid"] is None
    assert run_json["evidence"]["pending"] and run_json["evidence"]["mode"] == "window_only"
    assert {s["uuid"] for s in run_json["selected"]} == TODAYS_PICKS
    assert not env.db.exists()


# --------------------------------------------------------------------------- #
# Real runs
# --------------------------------------------------------------------------- #
async def test_real_run_records_the_ready_event_and_seeds_the_baseline(env):
    report = await run(env, dry_run=False, assignee="alice@jira")
    assert step(report, "evidence_shadow").data["ledger_writes"] == ["app_baseline", "inflight"]
    ledger = Ledger(env.db)
    assert ledger.get_baseline(APP, ENV) == BASELINE
    row = ledger.current_inflight("APP-4242", APP)
    assert row.status == "ready" and row.ready_at == T1 and row.assignee == "alice@jira" and row.appian_user == DEV
    counts = ledger.table_counts()
    assert counts["claims"] == counts["ref_graph"] == counts["deploy_reads"] == 0     # not Phase 2's tables
    assert counts["shipped"] == 0


async def test_real_run_does_not_overwrite_an_existing_baseline(env):
    Ledger(env.db).set_baseline(APP, ENV, dt("2026-11-15T00:00:00Z"))
    report = await run(env, dry_run=False)
    assert step(report, "evidence_shadow").data["ledger_writes"] == ["inflight"]
    assert Ledger(env.db).get_baseline(APP, ENV) == dt("2026-11-15T00:00:00Z")


async def test_ready_event_feeds_the_next_tickets_window(env):
    await run(env, dry_run=False, assignee="alice@jira")           # APP-4242 reaches Ready for Test at T1
    env.mp.setattr(a, "_utcnow", lambda: dt("2026-11-25T09:00:00Z"))
    report = make_report(ticket_id="APP-4300", run_id="r2")
    p = make_payload(TICKET, ticket_id="APP-4300", assignee="alice@jira")
    p.timestamp = dt("2026-11-25T12:00:00Z")
    await a.PackagingWorkflow(env.hub).run(p, report, dry_run=True)
    window = step(report, "evidence_shadow").data["attribution"]["window"]
    assert window["start_source"] == "previous_ready_for_test" and window["start"] == T1.isoformat()


# --------------------------------------------------------------------------- #
# Failures stay inside the shadow
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("error", [
    McpToolError("Internal server error", server=a.DEV_MCP, tool="listObjects"),
    McpTimeoutError("timed out", server=a.DEV_MCP, tool="listObjects"),
])
async def test_a_shadow_failure_is_a_warning_and_the_picks_are_unaffected(env, error):
    clean = await run(env, flag=False)
    env.hub.responses["listObjects"] = error
    report = await run(env, flag=True)
    assert report.state == "succeeded"
    st = step(report, "evidence_shadow")
    assert st.status == "warning" and "picks unaffected" in st.detail
    assert st.data["error_type"] == type(error).__name__
    assert report.evidence is None
    assert picks(report) == picks(clean)


async def test_a_malformed_evidence_response_does_not_fail_the_run(env):
    env.hub.responses["listObjects"] = {"unexpected": True}
    report = await run(env)
    assert report.state == "succeeded" and step(report, "evidence_shadow").status == "warning"
    assert {s.uuid for s in report.selected} == TODAYS_PICKS


async def test_a_real_run_with_an_unwritable_ledger_still_packages(env):
    env.mp.setattr(a, "PICKER_DB_PATH", str(env.db.parent))          # a directory, not a database file
    report = await run(env, dry_run=False)
    assert report.state == "succeeded" and report.package_uuid == "pkg-new"
    assert step(report, "evidence_shadow").status == "warning"
    assert {s.uuid for s in report.selected} == TODAYS_PICKS


async def test_a_guard_violation_inside_the_shadow_is_not_swallowed(env):
    async def bad(self, *args, **kwargs):
        raise a.DryRunViolation("shadow tried to write")

    env.mp.setattr("picker_evidence.discover_pending", bad)
    env.mp.setattr(a, "discover_pending", bad)
    with pytest.raises(a.DryRunViolation):
        await run(env)
