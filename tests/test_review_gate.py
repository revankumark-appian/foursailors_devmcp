"""Phase 5b: the review gate and POST /runs/{run_id}/review (stubs only).

`busy_env` is the full Project Tracker history: the proposal has review items and a conflict (PT_revc holds a
save made after the ticket's work window), so a v2 real run stops with `needs_review` and waits for a person.
"""

from __future__ import annotations

import logging

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from evidence_support import APP
from picking_support import CUSTOMER, PT_INTERFACE1, PT_REV, PT_REVC, PT_TESTTT
from real_run_support import RealEnv, busy_world, clean_world, step


@pytest.fixture
def env(monkeypatch, tmp_path):
    return RealEnv(monkeypatch, tmp_path, busy_world())


@pytest.fixture
def client():
    return TestClient(a.app)


async def waiting(env):
    report = await env.run()
    assert report.state == "needs_review"
    return report


def review(client, run_id, *, sync=True, **body):
    body.setdefault("reviewer", "alice")
    return client.post(f"/runs/{run_id}/review" + ("?sync=true" if sync else ""), json=body)


def tokens(env, ticket, uuid):
    return sorted((c["version_token"] for c in env.claims(ticket) if c["object_uuid"] == uuid), key=int)


# --------------------------------------------------------------------------- #
# The gate
# --------------------------------------------------------------------------- #
async def test_a_proposal_with_review_items_and_conflicts_stops_for_review(env):
    report = await waiting(env)
    assert report.http_status == 200 and report.finished_at and report.error is None
    gate = step(report, "review_gate")
    assert gate.status == "warning" and "POST /runs/run-APP-4242/review" in gate.detail
    assert report.proposal["review"] and report.proposal["conflicts"]
    assert [c["object"]["uuid"] for c in a._blocking_conflicts(report.proposal)] == [PT_REVC]
    assert PT_TESTTT in [c["object"]["uuid"] for c in report.proposal["conflicts"]]    # denylisted: shown, not blocking
    assert env.hub.tools().count("createPackage") == 0 and "validateDesignObject" not in env.hub.tools()
    assert env.claims() == [] and report.claims is None and report.package_uuid is None
    assert [o.name for o in report.selected] == ["PT_rev"]               # what would go straight in, shown, not packaged


async def test_a_clean_proposal_goes_straight_through_and_never_needs_review(monkeypatch, tmp_path):
    clean = RealEnv(monkeypatch, tmp_path / "clean", clean_world())
    report = await clean.run()
    assert report.state == "succeeded" and step(report, "review_gate").status == "ok"


async def test_only_excluded_objects_never_block_the_gate(monkeypatch, tmp_path):
    clean = RealEnv(monkeypatch, tmp_path / "clean", clean_world())
    report = await clean.run()
    assert report.proposal["excluded"] and not report.proposal["review"] and report.state == "succeeded"


async def test_the_run_is_listed_and_readable_with_the_new_state(env, client):
    report = await waiting(env)
    got = client.get(f"/runs/{report.run_id}")
    assert got.status_code == 200 and got.json()["state"] == "needs_review" and got.json()["proposal"]["review"]
    assert any(r["state"] == "needs_review" for r in client.get("/runs").json())


def test_the_mock_board_tolerates_the_new_states():
    import mock_jira_app as board

    for state in ("needs_review", "held"):
        result = board.RunResult(state=state, proposal_counts={"auto": 1, "review": 2, "excluded": 0, "conflicts": 1})
        assert board.RunResult.model_validate_json(result.model_dump_json()).state == state
    assert "needs_review" in board.PAGE_HTML if hasattr(board, "PAGE_HTML") else True


# --------------------------------------------------------------------------- #
# Rejections: nothing changes
# --------------------------------------------------------------------------- #
async def test_review_of_a_run_that_is_not_waiting_is_a_409(env, client):
    ok = await env.run(ticket="APP-1", mode="v2", objects=("PT_rev",))               # also stops for review
    assert review(client, ok.run_id, exclude=[PT_REVC]).status_code == 200            # now it has completed
    again = review(client, ok.run_id, exclude=[PT_REVC])
    assert again.status_code == 409 and "needs_review" in again.json()["detail"]
    assert review(client, "no-such-run").status_code == 404


async def test_an_object_that_is_not_in_the_inventory_is_never_invented(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, include=["ffffffff-0000-4000-8000-000000000000"], exclude=[PT_REVC])
    assert resp.status_code == 422 and resp.json()["error_code"] == "review_rejected"
    assert "never invented" in resp.json()["error"]
    assert a.store.get(report.run_id).state == "needs_review" and "createPackage" not in env.hub.tools()


async def test_every_conflict_needs_a_decision(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id)
    assert resp.status_code == 422 and "every conflict needs a decision" in resp.json()["error"]
    assert "PT_revc" in resp.json()["error"] and a.store.get(report.run_id).state == "needs_review"


async def test_a_decision_for_an_object_without_a_conflict_is_rejected(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, conflict_decisions={PT_REVC: "override", PT_REV: "bundle"})
    assert resp.status_code == 422 and "have no conflict" in resp.json()["error"]


async def test_a_decision_must_be_bundle_hold_or_override(env, client):
    report = await waiting(env)
    assert review(client, report.run_id, conflict_decisions={PT_REVC: "ship-it"}).status_code == 422


async def test_exclude_must_name_a_candidate_and_cannot_clash_with_include(env, client):
    report = await waiting(env)
    r1 = review(client, report.run_id, exclude=["not-a-candidate"], conflict_decisions={PT_REVC: "override"})
    assert r1.status_code == 422 and "not a candidate" in r1.json()["error"]
    r2 = review(client, report.run_id, include=[CUSTOMER], exclude=[CUSTOMER, PT_REVC])
    assert r2.status_code == 422 and "same object" in r2.json()["error"]


async def test_a_reviewer_is_required(env, client):
    report = await waiting(env)
    assert client.post(f"/runs/{report.run_id}/review", json={"include": []}).status_code == 422
    assert client.post(f"/runs/{report.run_id}/review", json={"reviewer": "", "include": []}).status_code == 422
    assert client.post(f"/runs/{report.run_id}/review", json={"reviewer": "x", "surprise": 1}).status_code == 422


# --------------------------------------------------------------------------- #
# The decisions
# --------------------------------------------------------------------------- #
async def test_hold_ends_the_run_as_held_and_leaves_the_ticket_unclaimed(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, conflict_decisions={PT_REVC: "hold"})
    assert resp.status_code == 200 and resp.json()["action"] == "held"
    held = a.store.get(report.run_id)
    assert held.state == "held" and held.package_uuid is None and held.review["held"] == [PT_REVC]
    assert "createPackage" not in env.hub.tools() and env.claims() == []
    assert env.ledger().claims_of_ticket(APP, "APP-4242") == []
    assert "held by alice" in step(held, "review").detail and held._resume is None
    assert review(client, report.run_id, exclude=[PT_REVC]).status_code == 409           # it is over


async def test_override_ships_the_object_and_claims_only_this_tickets_versions(env, client, caplog):
    report = await waiting(env)
    with caplog.at_level(logging.WARNING):
        resp = review(client, report.run_id, conflict_decisions={PT_REVC: "override"})
    assert resp.status_code == 200 and resp.json()["action"] == "completed"
    done = a.store.get(report.run_id)
    assert done.state == "succeeded" and sorted(o.uuid for o in done.selected) == sorted([PT_REV, PT_REVC])
    assert tokens(env, "APP-4242", PT_REVC) == ["1", "2", "3", "4", "5"]                  # version 6 is not this ticket's
    assert tokens(env, "APP-4242", PT_REV) == ["1"]
    assert any("override" in r.message and PT_REVC in r.message for r in caplog.records if r.levelno >= logging.WARNING)
    review_step = step(done, "review")
    assert review_step.status == "warning" and "OVERRIDE" in review_step.detail
    assert done.review["overrides"] == [PT_REVC] and done.review["reviewer"] == "alice"
    revc = next(o for o in done.selected if o.uuid == PT_REVC)
    assert revc.origin == "seed" and revc.reason == "approved by alice (override)" and revc.tier == "approved"


async def test_bundle_ships_the_object_and_claims_all_its_pending_versions(env, client):
    env.claim_other("APP-200", PT_REVC, "6", name="PT_revc", type_="EXPRESSION_RULE")      # version 6 is APP-200's
    report = await waiting(env)
    conflict = report.proposal["conflicts"][0]
    assert conflict["kind"] == "claimed_by_other_ticket" and conflict["claimed_by"] == ["APP-200"]
    assert review(client, report.run_id, conflict_decisions={PT_REVC: "bundle"}).status_code == 200
    mine = env.claims("APP-4242")
    assert tokens(env, "APP-4242", PT_REVC) == ["1", "2", "3", "4", "5", "6"]               # ALL pending versions
    assert {tuple(c["carries"] if isinstance(c["carries"], list) else __import__("json").loads(c["carries"]))
            for c in mine if c["object_uuid"] == PT_REVC} == {("APP-200", "user:admin.user")}
    assert [c["state"] for c in env.claims("APP-200")] == ["claimed"]                       # theirs is untouched


async def test_a_bundle_carries_the_other_users_whose_saves_it_ships(env, client):
    report = await waiting(env)                                                            # version 6 is by a person, unclaimed
    assert review(client, report.run_id, conflict_decisions={PT_REVC: "bundle"}).status_code == 200
    import json

    carried = {x for c in env.claims("APP-4242") if c["object_uuid"] == PT_REVC for x in json.loads(c["carries"])}
    assert carried and all(x.startswith("user:") for x in carried)


async def test_include_adds_an_object_that_has_no_unshipped_changes_and_says_so(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, include=[CUSTOMER], conflict_decisions={PT_REVC: "override"})
    assert resp.status_code == 200
    done = a.store.get(report.run_id)
    customer = next(o for o in done.selected if o.uuid == CUSTOMER)
    assert customer.origin == "seed" and customer.reason == "approved by alice; it has no unshipped changes"
    assert CUSTOMER in [o["uuid"] for o in env.hub.args_for("addPackageObjects")[-1]["objects"]]
    assert tokens(env, "APP-4242", CUSTOMER) == []                                         # nothing unshipped to claim


async def test_include_of_a_pending_object_is_approved_without_the_no_changes_note(env, client):
    report = await waiting(env)
    review(client, report.run_id, include=[PT_INTERFACE1], conflict_decisions={PT_REVC: "override"})
    done = a.store.get(report.run_id)
    assert next(o for o in done.selected if o.uuid == PT_INTERFACE1).reason == "approved by alice"


async def test_exclude_drops_a_candidate_and_records_why(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, include=[CUSTOMER], exclude=[PT_REV, PT_REVC])
    assert resp.status_code == 200
    done = a.store.get(report.run_id)
    assert [o.uuid for o in done.selected] == [CUSTOMER]
    assert {e["uuid"] for e in done.review["exclude"]} == {PT_REV, PT_REVC}
    assert all(e["reason"] == "excluded by alice" for e in done.review["exclude"])
    assert env.claims() == []                                                              # nothing in the package had changes


async def test_excluding_the_conflicting_object_needs_no_decision_for_it(env, client):
    report = await waiting(env)
    assert review(client, report.run_id, exclude=[PT_REVC]).status_code == 200
    done = a.store.get(report.run_id)
    assert [o.uuid for o in done.selected] == [PT_REV] and tokens(env, "APP-4242", PT_REV) == ["1"]


async def test_after_valid_decisions_the_run_validates_creates_and_claims(env, client):
    report = await waiting(env)
    review(client, report.run_id, conflict_decisions={PT_REVC: "override"})
    done = a.store.get(report.run_id)
    names = [s.name for s in done.steps]
    assert names[names.index("review_gate"):] == ["review_gate", "review", "validate_objects", "create_package",
                                                   "write_claims", "check_target_env"]
    assert done.package_uuid == "pkg-1" and done.state == "succeeded" and done.finished_at


async def test_nothing_to_package_after_a_review_fails_clearly(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, exclude=[PT_REV, PT_REVC])
    assert resp.status_code == 422 and resp.json()["error_code"] == "objects_not_found"
    assert "found no object to package" in resp.json()["error"] and env.created == []
    assert a.store.get(report.run_id).state == "failed"


async def test_a_claim_taken_while_the_run_waited_stops_the_reviewed_run(env, client):
    report = await waiting(env)
    env.claim_other("APP-300", PT_REV, "1", name="PT_rev", type_="CONSTANT")               # someone claimed it meanwhile
    resp = review(client, report.run_id, exclude=[PT_REVC])
    assert resp.status_code == 409 and resp.json()["error_code"] == "claim_conflict"
    assert env.created == [] and env.claims("APP-4242") == []


async def test_a_detached_review_is_accepted_and_refuses_a_second_post(env, client):
    report = await waiting(env)
    resp = review(client, report.run_id, sync=False, exclude=[PT_REVC])
    assert resp.status_code == 202 and resp.json()["action"] == "accepted"
    assert review(client, report.run_id, sync=False, exclude=[PT_REVC]).status_code == 409
