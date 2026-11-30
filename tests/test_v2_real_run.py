"""Phase 5b: a v2 REAL run end to end (stubs only), and the claims it writes.

Claims are written in one transaction after createPackage AND addPackageObjects both succeeded, and never
otherwise. A dry run writes none. Legacy (off) runs are unchanged.
"""

from __future__ import annotations

import asyncio
import json

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from evidence_support import APP, ENV, dt
from picking_support import PT_REV, mutating_dev_calls
from real_run_support import RealEnv, clean_world, step


@pytest.fixture
def env(monkeypatch, tmp_path):
    return RealEnv(monkeypatch, tmp_path, clean_world())


# --------------------------------------------------------------------------- #
# Straight through, and what it writes
# --------------------------------------------------------------------------- #
async def test_a_clean_v2_real_run_goes_straight_through_to_a_package_and_claims(env):
    report = await env.run()
    assert report.state == "succeeded" and report.http_status == 200 and not report.dry_run
    names = [s.name for s in report.steps]
    assert names[-6:] == ["decide_tiers", "review_gate", "validate_objects", "create_package", "write_claims",
                          "check_target_env"]
    assert step(report, "review_gate").status == "ok" and "straight through" in step(report, "review_gate").detail
    assert report.package_uuid == "pkg-1" and report.package_name == "APP-4242 Auto Package"
    assert [o["uuid"] for o in env.hub.args_for("addPackageObjects")[-1]["objects"]] == [PT_REV]
    (claim,) = env.claims()
    assert (claim["ticket_id"], claim["run_id"], claim["version_token"], claim["state"]) == (
        "APP-4242", "run-APP-4242", "1", "claimed")
    assert (claim["object_name"], claim["object_type"], claim["object_uuid"], claim["app_uuid"]) == (
        "PT_rev", "CONSTANT", PT_REV, APP)
    assert report.claims == {"ticket_id": "APP-4242", "written": 1, "objects": ["PT_rev"]}
    assert step(report, "write_claims").data["claims"][0]["name"] == "PT_rev"


async def test_claims_are_written_after_both_package_calls(env):
    await env.run()
    tools = env.hub.tools()
    assert tools.index("createPackage") < tools.index("addPackageObjects")
    assert env.claims()                                   # and only then


async def test_v2_real_runs_tick_the_ready_marker_like_shadow_does(env):
    await env.run()
    assert env.ledger().current_inflight("APP-4242", APP).status == "ready"


# --------------------------------------------------------------------------- #
# No claims unless everything succeeded: no half-state
# --------------------------------------------------------------------------- #
async def test_no_claims_when_package_creation_fails(env):
    env.hooks["createPackage"] = lambda args: (_ for _ in ()).throw(
        McpToolError("Internal server error", server=a.DEV_MCP, tool="createPackage"))
    with pytest.raises(McpToolError):
        await env.run()
    assert env.claims() == [] and env.created == []


@pytest.mark.parametrize("answer", [
    {"success": False, "failed": 1},                       # the body says it failed
    {"success": True, "failed": 2},                        # partial success: 2 objects did not attach
    "Error: object not found",                             # a plain-text answer is an error
])
async def test_no_claims_when_adding_objects_fails_or_only_partly_succeeds(env, answer):
    env.add_response = answer
    with pytest.raises(a.PackagingError):
        await env.run()
    assert env.claims() == []
    assert env.created and "write_claims" not in [s.name for s in a.store.get("run-APP-4242").steps]


async def test_a_failed_run_leaves_no_claims_even_after_an_earlier_success_for_another_ticket(env):
    await env.run(ticket="APP-1")
    env.ledger().release_ticket(None, "APP-1")
    env.add_response = {"success": False, "failed": 1}
    env.packages.clear()
    with pytest.raises(a.PackagingError):
        await env.run(ticket="APP-2")
    assert {c["ticket_id"] for c in env.claims()} <= {"APP-1"}


async def test_a_validation_failure_stops_before_anything_is_created(env):
    env.hub.responses["validateDesignObject"] = {"hasErrors": True, "errors": [{"message": "broken"}],
                                                 "hasWarnings": False, "warnings": []}
    with pytest.raises(a.ObjectValidationError):
        await env.run()
    assert "createPackage" not in env.hub.tools() and env.claims() == []


async def test_a_claim_taken_while_validating_stops_the_run_before_the_package(env):
    # another ticket's webhook claims the same version after this run read the evidence
    env.hub.responses["validateDesignObject"] = lambda args: (
        env.claim_other("APP-9", PT_REV, "1", name="PT_rev") or {"hasErrors": False, "errors": [],
                                                                  "hasWarnings": False, "warnings": []})
    with pytest.raises(a.TicketClaimConflictError) as err:
        await env.run()
    assert err.value.code == "claim_conflict" and err.value.http_status == 409 and "APP-9" in str(err.value)
    assert "createPackage" not in env.hub.tools()
    assert [c["ticket_id"] for c in env.claims()] == ["APP-9"]


async def test_a_claim_taken_between_the_package_and_the_claim_write_writes_nothing(env):
    env.hooks["addPackageObjects"] = lambda args: env.claim_other("APP-9", PT_REV, "1", name="PT_rev")
    with pytest.raises(a.TicketClaimConflictError) as err:
        await env.run()
    assert "exists but nothing was claimed" in str(err.value)
    assert [c["ticket_id"] for c in env.claims()] == ["APP-9"]              # not one row for this ticket
    assert a.store.get("run-APP-4242").package_uuid == "pkg-1"             # the package is on the record


# --------------------------------------------------------------------------- #
# Dry runs, legacy, rework
# --------------------------------------------------------------------------- #
async def test_a_v2_dry_run_writes_no_claims_and_nothing_else(env):
    report = await env.run(dry_run=True)
    assert report.dry_run and report.state == "succeeded" and report.package_uuid is None
    assert not env.db.exists() and mutating_dev_calls(env.hub) == []
    assert step(report, "evidence_shadow").data["ledger_writes"] == []
    assert step(report, "write_claims") is None and step(report, "review_gate") is None


async def test_legacy_off_mode_real_run_is_unchanged_and_claims_nothing(env):
    report = await env.run(mode="off")
    assert report.state == "succeeded" and report.package_name == "APP-4242 Auto Package"
    assert "listPackages" not in env.hub.tools()                        # no name lookup in legacy mode
    assert not env.db.exists()
    assert [s.name for s in report.steps][-3:] == ["validate_objects", "create_package", "check_target_env"]


async def test_legacy_off_mode_still_fails_on_a_taken_package_name(env):
    env.packages.append("APP-4242 Auto Package")
    with pytest.raises(McpToolError, match="already exists"):
        await env.run(mode="off")


async def test_shadow_mode_real_run_claims_nothing(env):
    report = await env.run(mode="shadow")
    assert report.state == "succeeded" and env.claims() == []


async def test_rework_keeps_the_tickets_own_claims_as_mine_and_takes_the_next_package_name(env):
    first = await env.run()
    assert first.package_name == "APP-4242 Auto Package"
    second = await env.run()                                           # the same ticket comes back
    third = await env.run()
    assert (second.state, third.state) == ("succeeded", "succeeded")        # its own claim is not a conflict
    assert second.package_name == "APP-4242 Auto Package r2" and third.package_name == "APP-4242 Auto Package r3"
    assert env.packages == ["APP-4242 Auto Package", "APP-4242 Auto Package r2", "APP-4242 Auto Package r3"]
    (claim,) = env.claims()                                            # renewed, not duplicated
    assert claim["run_id"] == "run-APP-4242" and claim["state"] == "claimed"
    assert not [t for t in env.hub.tools() if t.startswith(("delete", "update", "remove"))]    # older packages untouched
    assert second.proposal["conflicts"] == [] and second.proposal["auto"][0]["name"] == "PT_rev"


async def test_a_taken_name_that_listing_could_not_see_is_retried_with_the_next_suffix(env):
    env.packages.append("APP-4242 Auto Package")
    env.hub.responses["listPackages"] = {"items": [], "total": 0}       # the listing does not show it
    report = await env.run()
    assert report.package_name == "APP-4242 Auto Package r2" and len(env.created) == 1


async def test_the_package_name_suffix_skips_every_taken_name(env):
    env.packages += ["APP-4242 Auto Package", "APP-4242 Auto Package r2", "app-4242 auto package r3"]
    report = await env.run()
    assert report.package_name == "APP-4242 Auto Package r4"


# --------------------------------------------------------------------------- #
# Two webhooks at once
# --------------------------------------------------------------------------- #
async def test_two_parallel_runs_cannot_claim_the_same_versions(env):
    a_run, b_run = await asyncio.gather(
        env.run(ticket="APP-1"), env.run(ticket="APP-2"), return_exceptions=True)
    reports = [a.store.get("run-APP-1"), a.store.get("run-APP-2")]
    states = sorted(r.state for r in reports)
    assert states == ["needs_review", "succeeded"]                      # one claimed it; the other sees that claim
    assert len(env.created) == 1
    claims = env.claims()
    assert len(claims) == 1 and claims[0]["ticket_id"] == next(r.ticket_id for r in reports if r.state == "succeeded")
    loser = next(r for r in reports if r.state == "needs_review")
    assert [c["kind"] for c in loser.proposal["conflicts"]] == ["claimed_by_other_ticket"]
    assert loser.proposal["conflicts"][0]["claimed_by"] == [claims[0]["ticket_id"]]


async def test_the_lock_is_per_application(env):
    async with a.app_lock("app-one"):
        async with asyncio.timeout(1):
            async with a.app_lock("app-two"):                          # a different application is not blocked
                pass
    assert a.app_lock("app-one") is a.app_lock("app-one") and a.app_lock("app-one") is not a.app_lock("app-two")


async def test_the_lock_holds_a_second_run_until_the_first_has_claimed(env):
    order: list[str] = []
    env.hooks["addPackageObjects"] = lambda args: order.append("first created")
    first = asyncio.create_task(env.run(ticket="APP-1"))
    await asyncio.sleep(0)
    second = asyncio.create_task(env.run(ticket="APP-2"))
    await asyncio.gather(first, second, return_exceptions=True)
    assert order == ["first created"]                                  # the second never reached createPackage
    assert len([c for c in env.claims()]) == 1


# --------------------------------------------------------------------------- #
# The webhook, and what the report looks like
# --------------------------------------------------------------------------- #
def test_the_webhook_runs_a_v2_real_run_and_the_report_carries_the_claims(env):
    from fastapi.testclient import TestClient

    resp = TestClient(a.app).post("/webhook/jira?sync=true", json={
        "ticket_id": "APP-7", "status": "Ready for Test", "timestamp": "2026-11-24T12:00:00Z",
        "metadata": {"target_env": ENV, "application_name": "Project Tracker", "comments": ["x"],
                     "appian_objects_to_package": ["PT_rev"]}})
    run = resp.json()["run"]
    assert resp.status_code == 200 and run["state"] == "succeeded" and run["claims"]["written"] == 1
    assert run["proposal"]["auto"][0]["name"] == "PT_rev"


async def test_legacy_report_json_has_no_new_keys(env):
    report = await env.run(mode="off")
    dumped = json.loads(report.model_dump_json())
    assert not {"proposal", "review", "claims"} & set(dumped)
    assert all(not {"tier", "signals", "change_summary"} & set(s) for s in dumped["selected"])
