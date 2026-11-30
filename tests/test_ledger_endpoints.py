"""Phase 5b: POST /ledger/mark-shipped, POST /tickets/{id}/release and GET /ledger (stubs only)."""

from __future__ import annotations

import copy

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from evidence_support import APP, dt
from picking_support import PT_REV, PT_REVC, pt_application_objects
from real_run_support import RealEnv, busy_world

PT_NAME = "Project Tracker"
GONE = "99999999-9999-4999-8999-999999999999"        # shipped once, deleted since


@pytest.fixture
def env(monkeypatch, tmp_path):
    return RealEnv(monkeypatch, tmp_path, busy_world())


@pytest.fixture
def client():
    return TestClient(a.app)


def newest_token(env, uuid):
    versions = env.world.list_versions({"uuid": uuid})["versions"]
    return next(v["version"] for v in versions if not v["isDraft"])


def mark(client, **body):
    body.setdefault("app", PT_NAME)
    body.setdefault("env", "target")
    return client.post("/ledger/mark-shipped", json=body)


def test_mark_shipped_by_name_records_the_current_version_with_name_and_type(env, client):
    resp = mark(client, objects=["PT_rev"], note="deployed by hand", marked_by="alice")
    assert resp.status_code == 200, resp.text
    token = newest_token(env, PT_REV)
    assert resp.json()["marked"] == [{"uuid": PT_REV, "name": "PT_rev", "type": "CONSTANT", "token": token}]
    row = env.ledger().shipped_for(APP, "target")[PT_REV]
    assert (row.version_token, row.name, row.type, row.evidence, row.ticket_id) == (token, "PT_rev", "CONSTANT", "manual", None)


def test_mark_shipped_accepts_a_uuid_and_several_objects(env, client):
    resp = mark(client, objects=[PT_REV, "pt_revc"])
    assert resp.status_code == 200 and {m["uuid"] for m in resp.json()["marked"]} == {PT_REV, PT_REVC}
    assert set(env.ledger().shipped_for(APP, "target")) == {PT_REV, PT_REVC}


def test_mark_shipped_flips_a_matching_claim(env, client):
    env.claim_other("APP-5", PT_REV, newest_token(env, PT_REV), name="PT_rev")
    assert mark(client, objects=["PT_rev"]).status_code == 200
    assert [c["state"] for c in env.claims("APP-5")] == ["shipped"]


def test_mark_shipped_never_invents_an_object(env, client):
    resp = mark(client, objects=["PT_rev", "No_such_object"])
    assert resp.status_code == 422 and "No_such_object" in resp.text
    assert env.ledger().shipped_for(APP, "target") == {}                       # nothing was written, not even PT_rev


def test_mark_shipped_refuses_an_ambiguous_name(env, client, monkeypatch):
    def listing(args):
        data = pt_application_objects()
        for bucket in data.values():
            if isinstance(bucket, dict):
                for item in list(bucket.get("items", [])):
                    if item.get("uuid") == PT_REV:
                        bucket["items"].append({**copy.deepcopy(item), "uuid": GONE})
        return data

    env.hub.responses["listApplicationObjects"] = listing
    resp = mark(client, objects=["PT_rev"])
    assert resp.status_code == 422 and "ambiguous" in resp.text and env.ledger().shipped_for(APP, "target") == {}


def test_mark_shipped_is_a_502_when_a_version_cannot_be_read(env, client):
    def broken(args):
        raise McpToolError("API error (HTTP 500)", server=a.DEV_MCP, tool="listObjectVersions")

    env.hub.responses["listObjectVersions"] = broken
    resp = mark(client, objects=["PT_rev"])
    assert resp.status_code == 502 and "PT_rev" in resp.text and env.ledger().shipped_for(APP, "target") == {}


def test_mark_shipped_validates_its_body_and_the_application(env, client):
    assert mark(client, objects=[]).status_code == 422
    assert client.post("/ledger/mark-shipped", json={"app": PT_NAME, "env": "target", "objects": ["x"], "x": 1}).status_code == 422
    assert mark(client, app="No such app", objects=["PT_rev"]).status_code == 404


# --------------------------------------------------------------------------- #
# Release
# --------------------------------------------------------------------------- #
def test_release_frees_a_tickets_unshipped_claims_and_leaves_shipped_ones(env, client):
    env.claim_other("APP-5", PT_REV, "1", name="PT_rev")
    env.claim_other("APP-5", PT_REVC, "1", name="PT_revc", type_="EXPRESSION_RULE")
    env.ledger().ship(APP, "target", [{"object_uuid": PT_REVC, "token": "1", "saved_on": None, "name": "PT_revc",
                                       "type": "EXPRESSION_RULE"}], ticket_id="APP-5", run_id="r", shipped_at=dt("2026-11-24T12:00:00Z"))
    resp = client.post("/tickets/APP-5/release")
    assert resp.status_code == 200 and resp.json()["count"] == 1
    assert resp.json()["released"][0]["uuid"] == PT_REV and resp.json()["released"][0]["name"] == "PT_rev"
    assert sorted((c["object_uuid"], c["state"]) for c in env.claims("APP-5")) == sorted([(PT_REV, "released"), (PT_REVC, "shipped")])
    assert client.post("/tickets/APP-5/release").json()["count"] == 0          # nothing left to release


def test_release_can_be_limited_to_one_application(env, client):
    env.claim_other("APP-5", PT_REV, "1", name="PT_rev")
    env.ledger().write_claims("other-app", "APP-5", "r", [{"object_uuid": GONE, "token": "1", "name": "X", "type": "CONSTANT"}],
                              claimed_at=dt("2026-11-24T12:00:00Z"))
    resp = client.post("/tickets/APP-5/release", params={"app": PT_NAME})
    assert resp.json()["count"] == 1 and resp.json()["app_uuid"] == APP
    assert [c.state for c in env.ledger().claims_of_ticket("other-app", "APP-5", ("claimed",))] == ["claimed"]
    assert client.post("/tickets/APP-5/release").json()["count"] == 1          # now the other one


def test_a_released_ticket_can_be_claimed_by_another(env, client):
    env.claim_other("APP-5", PT_REV, "1", name="PT_rev")
    client.post("/tickets/APP-5/release")
    env.claim_other("APP-6", PT_REV, "1", name="PT_rev")                        # would raise while APP-5 held it


# --------------------------------------------------------------------------- #
# GET /ledger
# --------------------------------------------------------------------------- #
def test_the_ledger_view_lists_pending_claimed_and_shipped_and_writes_nothing(env, client):
    env.claim_other("APP-5", PT_REV, "1", name="PT_rev")
    env.ledger().ship(APP, "target", [{"object_uuid": GONE, "token": "4", "saved_on": None, "name": "Deleted_rule",
                                       "type": "EXPRESSION_RULE"}], ticket_id="APP-3", run_id="r", shipped_at=dt("2026-11-24T12:00:00Z"))
    before = env.db.read_bytes()
    n_calls = len(env.hub.calls)
    resp = client.get("/ledger", params={"app": PT_NAME, "env": "target"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["app"] == {"uuid": APP, "name": PT_NAME} and body["env"] == "target"
    assert body["pending"] and all({"uuid", "name", "type", "versions"} <= set(p) for p in body["pending"])
    assert [(c["uuid"], c["name"], c["ticket_id"], c["token"]) for c in body["claimed"]] == [(PT_REV, "PT_rev", "APP-5", "1")]
    shipped = {s["uuid"]: s for s in body["shipped"]}
    assert shipped[GONE]["name"] == "Deleted_rule" and shipped[GONE]["in_inventory"] is False      # a deleted object keeps its name
    assert env.db.read_bytes() == before                                                           # not a byte written
    asked = [t for _, t, _ in env.hub.calls[n_calls:]]
    assert asked and all(a.is_read_only_tool(t) for t in asked), asked


def test_the_ledger_view_with_no_ledger_file_creates_none(env, client):
    assert not env.db.exists()
    resp = client.get("/ledger", params={"app": PT_NAME, "env": "target"})
    assert resp.status_code == 200 and resp.json()["claimed"] == [] and resp.json()["shipped"] == []
    assert not env.db.exists()


def test_the_ledger_view_needs_an_application(env, client):
    assert client.get("/ledger", params={"env": "target"}).status_code == 422
    assert client.get("/ledger", params={"app": "No such app", "env": "target"}).status_code == 404
