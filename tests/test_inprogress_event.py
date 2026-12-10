"""The In Progress event: records an inflight row and the {uuid: lastModifiedOn}
snapshot, answers 200, and writes nothing on a dry run. Other statuses stay ignored."""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from evidence_support import APP, DEV, ENV, OTHER, World, config, dt, evidence_hub, pt_world, ver
from picker_ledger import Ledger
from picking_support import mutating_dev_calls

T0 = dt("2026-11-24T10:00:00Z")


def body(ticket="APP-4300", status="In Progress", **meta):
    metadata = {"target_env": ENV, "application_name": "Project Tracker", "assignee": "alice@jira"}
    metadata.update(meta)
    return {"ticket_id": ticket, "status": status, "summary": "Add region to Project", "metadata": metadata}


@pytest.fixture
def env(monkeypatch, tmp_path):
    world = pt_world()
    hub = evidence_hub(world)
    db = tmp_path / "state" / "picker.db"
    monkeypatch.setattr(a.hub, "call", hub.call)
    monkeypatch.setattr(a, "PICKER_DB_PATH", str(db))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=dt("2026-11-20T00:00:00Z")))
    monkeypatch.setattr(a, "_utcnow", lambda: T0)
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", False)     # the event is recorded regardless of the flag
    return type("Env", (), {"world": world, "hub": hub, "db": db, "client": TestClient(a.app)})


def ledger_of(env) -> Ledger:
    return Ledger(env.db)


def test_in_progress_records_the_row_and_the_snapshot_and_returns_200(env):
    resp = env.client.post("/webhook/jira", json=body())
    assert resp.status_code == 200
    out = resp.json()
    assert out["action"] == "in_progress_recorded" and out["ticket_id"] == "APP-4300"
    assert out["developers"] == [{"jira": "alice@jira", "appian": DEV}] and out["unmapped_developers"] == []
    assert out["application_uuid"] == APP
    assert out["snapshot"] == {"status": "stored", "objects": len(env.world.objects), "taken_at": T0.isoformat()}

    ledger = ledger_of(env)
    row = ledger.current_inflight("APP-4300", APP)
    assert (row.status, row.assignee, row.appian_user, row.started_at) == ("in_progress", "alice@jira", DEV, T0)
    snap = ledger.latest_snapshot("APP-4300", APP)
    assert snap.taken_at == T0 and set(snap.objects) == set(env.world.objects)
    assert snap.objects[next(iter(env.world.objects))] is not None


def test_snapshot_values_are_the_last_modified_times(env):
    env.client.post("/webhook/jira", json=body())
    snap = ledger_of(env).latest_snapshot("APP-4300", APP)
    assert snap.objects["_a-0000f098-a220-8000-9ba8-011c48011c48_10635"] == dt("2026-11-24T12:19:19.712Z")   # PT_revc
    assert snap.objects["0002f0c2-4bc7-8000-f9e7-7f0000014e7a"] == dt("2026-11-24T12:19:15.416Z")             # PT_testtt: the draft does not count


def test_the_event_seeds_the_configured_baseline(env):
    env.client.post("/webhook/jira", json=body())
    assert ledger_of(env).get_baseline(APP, ENV) == dt("2026-11-20T00:00:00Z")


def test_the_event_only_reads_from_appian_and_creates_no_run(env):
    runs_before = len(a.store.list(200))
    env.client.post("/webhook/jira", json=body())
    assert mutating_dev_calls(env.hub) == []
    # list_environments (Deployment MCP, read only) picks the environment the baseline is recorded against.
    assert set(env.hub.tools()) <= {"listApplications", "listObjects", "list_environments"}
    assert len(a.store.list(200)) == runs_before
    assert env.hub.max_in_flight == 1


def test_listing_is_paged_for_the_snapshot(env, monkeypatch):
    big = World()
    for i in range(120):
        big.add(f"i-{i:03d}", f"S_{i:03d}", "INTERFACE", [ver("1", "dev", f"2026-11-21T10:{i % 60:02d}:00+00:00")])
    hub = evidence_hub(big)
    monkeypatch.setattr(a.hub, "call", hub.call)
    out = env.client.post("/webhook/jira", json=body()).json()
    assert out["snapshot"]["objects"] == 120
    assert [c["offset"] for c in hub.args_for("listObjects")] == [0, 50, 100]


def test_unmapped_assignee_is_recorded_and_reported(env):
    out = env.client.post("/webhook/jira", json=body(assignee="carol@jira")).json()
    assert out["unmapped_developers"] == ["carol@jira"]
    row = ledger_of(env).current_inflight("APP-4300", APP)
    assert row.appian_user is None and row.assignee == "carol@jira"
    assert row.developers == [{"jira": "carol@jira", "appian": None}]


def test_developers_list_is_recorded_with_the_first_mapped_user(env):
    out = env.client.post("/webhook/jira", json=body(assignee=None, developers=["bob@jira", "alice@jira"])).json()
    assert [d["appian"] for d in out["developers"]] == [OTHER, DEV]
    row = ledger_of(env).current_inflight("APP-4300", APP)
    assert row.appian_user == OTHER and row.assignee == "bob@jira"


def test_event_without_any_developer_is_still_recorded(env):
    out = env.client.post("/webhook/jira", json=body(assignee=None)).json()
    assert out["developers"] == [] and ledger_of(env).current_inflight("APP-4300", APP).assignee is None


def test_explicit_work_started_at_does_not_change_the_event_record_time(env):
    env.client.post("/webhook/jira", json=body(work_started_at="2026-11-24T09:15:00Z"))
    # The event records when the ticket started; work_started_at is for the Ready for Test payload.
    assert ledger_of(env).current_inflight("APP-4300", APP).started_at == T0


def test_a_second_event_for_the_same_ticket_is_rework(env):
    env.client.post("/webhook/jira", json=body())
    env.client.post("/webhook/jira", json=body())
    with sqlite3.connect(env.db) as conn:
        assert [r[0] for r in conn.execute("SELECT status FROM inflight ORDER BY id")] == ["superseded", "in_progress"]
    assert ledger_of(env).table_counts()["inflight_snapshot"] == 2 * len(env.world.objects)


def test_a_failed_snapshot_is_reported_but_the_event_is_still_recorded(env, monkeypatch):
    hub = evidence_hub(env.world, listObjects=McpToolError("Internal server error", server=a.DEV_MCP, tool="listObjects"))
    monkeypatch.setattr(a.hub, "call", hub.call)
    resp = env.client.post("/webhook/jira", json=body())
    assert resp.status_code == 200
    out = resp.json()
    assert out["snapshot"]["status"] == "failed" and "Internal server error" in out["snapshot"]["error"]
    assert ledger_of(env).current_inflight("APP-4300", APP) is not None
    assert ledger_of(env).latest_snapshot("APP-4300", APP) is None


def test_unknown_application_is_a_422_and_records_nothing(env, monkeypatch):
    hub = evidence_hub(env.world, listApplications={"items": [], "total": 0})
    monkeypatch.setattr(a.hub, "call", hub.call)
    resp = env.client.post("/webhook/jira", json=body())
    assert resp.status_code == 422 and resp.json()["error_code"] == "application_not_found"
    assert not env.db.exists()


# -- dry run and other statuses -------------------------------------------- #
def test_dry_run_writes_nothing_and_calls_nothing(env):
    resp = env.client.post("/webhook/jira?dry_run=true", json=body())
    assert resp.status_code == 200
    out = resp.json()
    assert out["action"] == "in_progress_dry_run" and "nothing was recorded" in out["message"]
    assert out["developers"] == [{"jira": "alice@jira", "appian": DEV}]
    assert env.hub.calls == []
    assert not env.db.exists() and not env.db.parent.exists()


def test_dry_run_leaves_an_existing_ledger_byte_for_byte_alone(env):
    env.client.post("/webhook/jira", json=body())
    snapshot = lambda: (env.db.read_bytes(), env.db.stat().st_mtime_ns)  # noqa: E731
    before = snapshot()
    counts = Ledger(env.db, readonly=True).table_counts()
    env.hub.calls.clear()
    env.client.post("/webhook/jira?dry_run=true", json=body(ticket="APP-4301"))
    assert snapshot() == before
    assert Ledger(env.db, readonly=True).table_counts() == counts
    assert env.hub.calls == []


def test_opening_an_up_to_date_ledger_does_not_write(env):
    env.client.post("/webhook/jira", json=body())
    before = (env.db.read_bytes(), env.db.stat().st_mtime_ns)
    Ledger(env.db)                      # a writable open of a ledger that is already current
    assert (env.db.read_bytes(), env.db.stat().st_mtime_ns) == before


@pytest.mark.parametrize("status", ["To Do", "Code Review", "Done", "Blocked"])
def test_other_statuses_stay_ignored(env, status):
    resp = env.client.post("/webhook/jira", json=body(status=status))
    assert resp.status_code == 200 and resp.json()["action"] == "ignored"
    assert env.hub.calls == [] and not env.db.exists()


def test_in_progress_matching_is_case_and_whitespace_insensitive(env):
    for status in ("in progress", "IN PROGRESS", "  In Progress "):
        assert env.client.post("/webhook/jira", json=body(status=status)).json()["action"] == "in_progress_recorded"


def test_the_in_progress_status_name_is_configurable(env, monkeypatch):
    monkeypatch.setattr(a, "IN_PROGRESS_STATUS", "doing")
    assert env.client.post("/webhook/jira", json=body(status="Doing")).json()["action"] == "in_progress_recorded"
    assert env.client.post("/webhook/jira", json=body(status="In Progress")).json()["action"] == "ignored"


def test_ready_for_test_still_triggers_packaging(env):
    resp = env.client.post("/webhook/jira?sync=true", json=body(status="Ready for Test", assignee=None,
                                                                   comments=["I changed the Project record type"]))
    assert resp.status_code == 200 and resp.json()["action"] == "completed"
    assert not env.db.exists()        # flag off: no ledger is created by packaging


# -- the payload contract ---------------------------------------------------- #
def test_new_metadata_fields_are_optional_and_old_payloads_are_unchanged():
    old = a.JiraMetadata.model_validate({"target_env": "target"})
    assert old.developers == [] and old.assignee is None and old.work_started_at is None
    new = a.JiraMetadata.model_validate({"target_env": "target", "developers": ["a@x"], "assignee": "a@x",
                                         "work_started_at": "2026-11-24T09:00:00Z"})
    assert new.work_started_at == dt("2026-11-24T09:00:00Z")
    with pytest.raises(Exception):
        a.JiraMetadata.model_validate({"target_env": "target", "bogus": 1})


def test_run_report_default_has_no_evidence():
    report = a.RunReport(run_id="r", ticket_id="APP-1", jira_status="x", target_env="target")
    assert report.model_dump()["evidence"] is None
