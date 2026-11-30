"""A run waiting for review survives an orchestrator restart (stubs only).

A restart is simulated the way it happens: the in-memory run store and the cached ledger handles are
dropped, and the start-up routine `load_persisted_runs` reads the runs back from SQLite.
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from evidence_support import APP, dt
from picking_support import PT_REVC
from real_run_support import RealEnv, busy_world, clean_world


@pytest.fixture
def env(monkeypatch, tmp_path):
    return RealEnv(monkeypatch, tmp_path, busy_world())


@pytest.fixture
def client():
    return TestClient(a.app)


def restart(env) -> int:
    env.mp.setattr(a, "store", a.RunStore())
    env.mp.setattr(a, "_ledgers", {})
    env.mp.setattr(a, "_app_locks", {})
    return a.load_persisted_runs()


def review(client, run_id, **body):
    body.setdefault("reviewer", "alice")
    return client.post(f"/runs/{run_id}/review?sync=true", json=body)


def saved(env, run_id):
    with sqlite3.connect(env.db) as conn:
        return conn.execute("SELECT state, context_json FROM runs WHERE run_id=?", (run_id,)).fetchone()


async def test_a_waiting_run_is_saved_with_its_context(env):
    report = await env.run()
    assert report.state == "needs_review"
    state, context = saved(env, report.run_id)
    assert state == "needs_review" and context
    assert {"payload", "inventory", "bundle"} <= set(__import__("json").loads(context))


async def test_after_a_restart_the_waiting_run_is_back_and_can_be_reviewed(env, client):
    before = await env.run()
    proposal = before.proposal
    assert restart(env) == 1
    report = a.store.get(before.run_id)
    assert report is not None and report.state == "needs_review" and report._resume is not None
    assert report.proposal == proposal and report.ticket_id == "APP-4242"
    assert client.get(f"/runs/{before.run_id}").json()["state"] == "needs_review"
    resp = review(client, before.run_id, conflict_decisions={PT_REVC: "override"})
    assert resp.status_code == 200 and resp.json()["action"] == "completed", resp.text
    done = a.store.get(before.run_id)
    assert done.state == "succeeded" and done.package_uuid and env.created
    assert {c["ticket_id"] for c in env.claims()} == {"APP-4242"}


async def test_a_bundle_decided_after_a_restart_claims_every_pending_version(env, client):
    env.claim_other("APP-200", PT_REVC, "6", name="PT_revc", type_="EXPRESSION_RULE")
    report = await env.run()
    restart(env)
    assert review(client, report.run_id, conflict_decisions={PT_REVC: "bundle"}).status_code == 200
    tokens = sorted((c["version_token"] for c in env.claims("APP-4242") if c["object_uuid"] == PT_REVC), key=int)
    assert tokens == ["1", "2", "3", "4", "5", "6"]                   # the restored evidence knew the pending versions


async def test_a_reviewed_run_drops_its_saved_context_and_cannot_be_reviewed_again(env, client):
    report = await env.run()
    restart(env)
    assert review(client, report.run_id, conflict_decisions={PT_REVC: "override"}).status_code == 200
    state, context = saved(env, report.run_id)
    assert state == "succeeded" and context is None
    restart(env)
    again = a.store.get(report.run_id)
    assert again.state == "succeeded" and again._resume is None and again.package_uuid == a.store.get(report.run_id).package_uuid
    assert review(client, report.run_id, conflict_decisions={PT_REVC: "override"}).status_code == 409


async def test_a_held_run_is_kept_as_a_report_only(env, client):
    report = await env.run()
    restart(env)
    resp = review(client, report.run_id, conflict_decisions={PT_REVC: "hold"})
    assert resp.json()["action"] == "held"
    state, context = saved(env, report.run_id)
    assert state == "held" and context is None
    restart(env)
    held = a.store.get(report.run_id)
    assert held.state == "held" and held._resume is None and held.review["held"] == [PT_REVC]
    assert review(client, report.run_id, exclude=[PT_REVC]).status_code == 409
    assert env.claims() == []


async def test_a_finished_run_comes_back_as_its_report(monkeypatch, tmp_path):
    env = RealEnv(monkeypatch, tmp_path / "clean", clean_world())
    report = await env.run()
    assert report.state == "succeeded"
    assert restart(env) == 1
    back = a.store.get(report.run_id)
    assert back.state == "succeeded" and back.package_uuid == report.package_uuid
    assert [s.name for s in back.steps] == [s.name for s in report.steps]
    assert back.claims == report.claims and back._resume is None


async def test_a_dry_run_is_never_saved(env):
    report = await env.run(dry_run=True)
    assert report.dry_run and not env.db.exists()
    assert restart(env) == 0


async def test_a_run_that_was_running_at_the_restart_comes_back_failed(env):
    r = a.RunReport(run_id="run-mid", ticket_id="APP-9", jira_status="Ready for Test", target_env="target", state="running")
    env.ledger().save_run(r.run_id, r.ticket_id, r.state, __import__("json").dumps(r.model_dump(mode="json")), None,
                          saved_at=dt("2026-11-24T12:00:00Z"))
    assert restart(env) == 1
    back = a.store.get("run-mid")
    assert back.state == "failed" and back.error_code == "interrupted_by_restart"


def test_starting_with_no_ledger_file_creates_none(env):
    assert not env.db.exists() and restart(env) == 0 and not env.db.exists()


async def test_a_run_that_cannot_be_read_back_is_skipped_not_fatal(env):
    ok = await env.run()
    env.ledger().save_run("run-bad", "APP-1", "needs_review", "{not json", None, saved_at=dt("2026-11-24T13:00:00Z"))
    assert restart(env) == 1 and a.store.get(ok.run_id) is not None and a.store.get("run-bad") is None


async def test_runs_older_than_the_limit_are_not_restored(env):
    led = env.ledger()
    for i in range(5):
        r = a.RunReport(run_id=f"run-{i}", ticket_id="APP-1", jira_status="x", target_env="target", state="succeeded")
        led.save_run(r.run_id, r.ticket_id, r.state, __import__("json").dumps(r.model_dump(mode="json")), None,
                     saved_at=dt(f"2026-11-24T1{i}:00:00Z"))
    env.mp.setattr(a, "store", a.RunStore())
    assert a.load_persisted_runs(limit=3) == 3
    assert [r.run_id for r in a.store.list(10)] == ["run-4", "run-3", "run-2"]


async def test_a_schema_2_ledger_is_upgraded_when_runs_are_first_saved(env, tmp_path):
    path = tmp_path / "v2.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("CREATE TABLE claims (id INTEGER PRIMARY KEY AUTOINCREMENT, app_uuid TEXT NOT NULL, "
                           "object_uuid TEXT NOT NULL, version_token TEXT, ticket_id TEXT NOT NULL, run_id TEXT, "
                           "state TEXT NOT NULL DEFAULT 'claimed'); PRAGMA user_version = 2;")
    from picker_ledger import Ledger

    Ledger(path).save_run("r", "APP-1", "held", "{}", None, saved_at=dt("2026-11-24T12:00:00Z"))
    assert Ledger(path, readonly=True).load_runs()[0]["run_id"] == "r"
