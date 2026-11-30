"""Phase 5b: the drift check before an export and the shipped records after a verified deploy (stubs only)."""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from evidence_support import FakeCdt, World, dt, ver
from picker_ledger import Ledger
from picker_deploy import TokenRead, find_drift, verified_rows
from test_deploy import StubHub, _clean, _report

APP_ID = "app-1"
ENV_NAME = "target"
RULE = "11111111-1111-4111-8111-111111111111"
CONST = "22222222-2222-4222-8222-222222222222"
CDT = "{urn:com:appian:types:PT}PT_Thing"
WHEN = dt("2026-11-24T12:00:00Z")


class DriftHub(StubHub):
    """The deploy stub plus the source-side reads: getPackage, listObjectVersions and getCustomDataType."""

    def __init__(self, world: World, package: list[dict], **kw):
        super().__init__(inspect_seq=[_clean()], **kw)
        self.world = world
        self.package = package
        self.on_export = None
        self.dev_calls: list[tuple[str, dict]] = []

    async def call(self, server, tool, arguments=None, **kw):
        if tool == "getPackage":
            self.calls.append(tool)
            return {"uuid": arguments["uuid"], "name": "pkg", "objects": self.package}
        if tool == "listObjectVersions":
            self.calls.append(tool)
            self.dev_calls.append((tool, arguments))
            return self.world.list_versions(arguments)
        if tool == "getCustomDataType":
            self.calls.append(tool)
            self.dev_calls.append((tool, arguments))
            return self.world.get_cdt(arguments)
        if tool == "export_package" and self.on_export:
            self.on_export()
        return await super().call(server, tool, arguments, **kw)


def make_world() -> World:
    w = World()
    w.add(RULE, "Rule1", "EXPRESSION_RULE", [ver("1", "dev.alice", "2026-11-24T11:00:00Z"),
                                              ver("2", "dev.alice", "2026-11-24T11:30:00Z")])
    w.add(CONST, "Const1", "CONSTANT", [ver("1", "dev.alice", "2026-11-24T11:10:00Z")])
    return w


def pkg_rows(*rows):
    return list(rows) or [{"uuid": RULE, "name": "Rule1", "type": "EXPRESSION_RULE"},
                          {"uuid": CONST, "name": "Const1", "type": "CONSTANT"}]


def claim(uuid, token, name, type_="EXPRESSION_RULE", ticket="APP-1"):
    a.get_ledger(readonly=False).write_claims(
        APP_ID, ticket, "r", [{"object_uuid": uuid, "token": token, "name": name, "type": type_}], claimed_at=WHEN)


def shipped():
    return a.get_ledger(readonly=True).shipped_for(APP_ID, ENV_NAME)


def claim_states(ticket="APP-1"):
    return sorted((c.object_uuid, c.token, c.state)
                  for c in a.get_ledger(readonly=True).claims_of_ticket(APP_ID, ticket, ("claimed", "shipped", "released")))


def step(report, name):
    return next((s for s in report.deploy_steps if s.name == name), None)


async def deploy(hub, **kw):
    report = _report(application_uuid=APP_ID)
    try:
        await a.DeploymentWorkflow(hub).run(report, ENV_NAME, inspect_first=True, **kw)
    except Exception:  # noqa: BLE001 - the test reads the report
        pass
    return report


# --------------------------------------------------------------------------- #
# A legacy run (no claims)
# --------------------------------------------------------------------------- #
async def test_a_legacy_deploy_without_claims_writes_shipped_rows_with_names_and_types():
    hub = DriftHub(make_world(), pkg_rows())
    r = await deploy(hub)
    assert r.deploy_state == "succeeded"
    rows = shipped()
    assert {u: (x.version_token, x.name, x.type, x.ticket_id) for u, x in rows.items()} == {
        RULE: ("2", "Rule1", "EXPRESSION_RULE", "APP-1"), CONST: ("1", "Const1", "CONSTANT", "APP-1")}
    assert step(r, "drift_check").status == "ok" and step(r, "record_shipped").status == "ok"


async def test_a_legacy_deploy_is_lenient_when_the_package_cannot_be_read():
    class NoPackage(DriftHub):
        async def call(self, server, tool, arguments=None, **kw):
            if tool == "getPackage":
                self.calls.append(tool)
                raise McpToolError("getPackage is not available", server="s", tool=tool)
            return await super().call(server, tool, arguments, **kw)

    hub = NoPackage(make_world(), pkg_rows())
    r = await deploy(hub)
    assert r.deploy_state == "succeeded" and shipped() == {}
    assert step(r, "drift_check").status == "warning" and step(r, "record_shipped").status == "skipped"


async def test_the_unscripted_stub_hub_still_deploys_with_no_ledger_writes():
    hub = StubHub(inspect_seq=[_clean()])
    r = _report()
    await a.DeploymentWorkflow(hub).run(r, "target", inspect_first=True)
    assert r.deploy_state == "succeeded" and shipped() == {}


# --------------------------------------------------------------------------- #
# A v2 run (claims)
# --------------------------------------------------------------------------- #
async def test_without_drift_the_claims_flip_to_shipped_after_the_deploy():
    claim(RULE, "1", "Rule1")
    claim(RULE, "2", "Rule1")
    claim(CONST, "1", "Const1", "CONSTANT")
    r = await deploy(DriftHub(make_world(), pkg_rows()))
    assert r.deploy_state == "succeeded"
    assert claim_states() == [(RULE, "1", "shipped"), (RULE, "2", "shipped"), (CONST, "1", "shipped")]
    assert shipped()[RULE].version_token == "2"


async def test_a_newer_version_blocks_the_deploy_before_the_export():
    claim(RULE, "1", "Rule1")                                # the ticket claimed v1; v2 was saved since
    hub = DriftHub(make_world(), pkg_rows())
    r = await deploy(hub)
    assert r.deploy_state == "needs_attention" and r.deploy_error_code == "drift_detected"
    assert "export_package" not in hub.calls and "deploy_package" not in hub.calls
    assert "Rule1" in r.deploy_error and "v2" in r.deploy_error and "dev.alice" in r.deploy_error
    assert "2026-11-24T11:30:00" in r.deploy_error
    assert "accept_drift" in r.deploy_error
    assert shipped() == {} and claim_states() == [(RULE, "1", "claimed")]
    drift = step(r, "drift_check").data["drift"][0]
    assert drift["uuid"] == RULE and drift["new_versions"][0]["token"] == "2" and drift["accepted"] is False


async def test_accept_drift_lets_the_deploy_through_and_ships_the_newer_version():
    claim(RULE, "1", "Rule1")
    hub = DriftHub(make_world(), pkg_rows())
    r = await deploy(hub, accept_drift=[RULE])
    assert r.deploy_state == "succeeded" and "export_package" in hub.calls
    assert shipped()[RULE].version_token == "2"              # what was in the export, not what was claimed
    assert claim_states() == [(RULE, "1", "shipped")]        # the older claim is covered by it
    assert step(r, "drift_check").status == "warning" and "accepted" in step(r, "drift_check").detail


async def test_accepting_one_object_does_not_accept_another():
    claim(RULE, "1", "Rule1")
    claim(CONST, "0", "Const1", "CONSTANT")
    hub = DriftHub(make_world(), pkg_rows())
    r = await deploy(hub, accept_drift=[RULE])
    assert r.deploy_state == "needs_attention" and "Const1" in r.deploy_error and "Rule1" not in r.deploy_error


async def test_an_object_that_cannot_be_read_blocks_a_claimed_ticket():
    claim(RULE, "2", "Rule1")

    class Broken(DriftHub):
        async def call(self, server, tool, arguments=None, **kw):
            if tool == "listObjectVersions":
                self.calls.append(tool)
                raise McpToolError("API error (HTTP 500)", server="s", tool=tool)
            return await super().call(server, tool, arguments, **kw)

    hub = Broken(make_world(), pkg_rows({"uuid": RULE, "name": "Rule1", "type": "EXPRESSION_RULE"}))
    r = await deploy(hub)
    assert r.deploy_state == "needs_attention" and r.deploy_error_code == "drift_detected"
    assert "could not be read" in r.deploy_error and "export_package" not in hub.calls


async def test_a_package_that_cannot_be_read_blocks_a_claimed_ticket():
    claim(RULE, "2", "Rule1")

    class NoPackage(DriftHub):
        async def call(self, server, tool, arguments=None, **kw):
            if tool == "getPackage":
                raise McpToolError("boom", server="s", tool=tool)
            return await super().call(server, tool, arguments, **kw)

    hub = NoPackage(make_world(), pkg_rows())
    r = await deploy(hub)
    assert r.deploy_state == "needs_attention" and r.deploy_error_code == "drift_unverifiable"
    assert "export_package" not in hub.calls


async def test_a_custom_data_type_is_read_with_getcustomdatatype():
    world = make_world()
    world.cdts[CDT] = FakeCdt(CDT, "5", "2026-11-24T11:40:00Z")
    claim(CDT, "5", "PT_Thing", "DATA_TYPE")
    hub = DriftHub(world, pkg_rows({"uuid": CDT, "name": "PT_Thing", "type": "{http://www.appian.com/ae/types/2009}DataType"}))
    r = await deploy(hub)
    assert r.deploy_state == "succeeded"
    assert [t for t, _ in hub.dev_calls] == ["getCustomDataType", "getCustomDataType"]
    assert hub.dev_calls[0][1] == {"typeReference": CDT}
    assert shipped()[CDT].version_token == "5" and shipped()[CDT].type == "DATA_TYPE"


async def test_a_cdt_saved_after_packaging_is_drift():
    world = make_world()
    world.cdts[CDT] = FakeCdt(CDT, "6", "2026-11-24T11:50:00Z")
    claim(CDT, "5", "PT_Thing", "DATA_TYPE")
    hub = DriftHub(world, pkg_rows({"uuid": CDT, "name": "PT_Thing", "type": "DATA_TYPE"}))
    r = await deploy(hub)
    assert r.deploy_error_code == "drift_detected" and "v6" in r.deploy_error


async def test_the_newest_non_draft_version_is_the_one_compared():
    world = make_world()
    world.save(RULE, "3", "dev.bob", "2026-11-24T11:45:00Z", draft=True)        # a draft is not a version
    claim(RULE, "2", "Rule1")
    hub = DriftHub(world, pkg_rows({"uuid": RULE, "name": "Rule1", "type": "EXPRESSION_RULE"}))
    r = await deploy(hub)
    assert r.deploy_state == "succeeded" and shipped()[RULE].version_token == "2"


# --------------------------------------------------------------------------- #
# Verification around the export
# --------------------------------------------------------------------------- #
async def test_a_change_during_the_export_leaves_that_object_pending_and_warns():
    claim(RULE, "2", "Rule1")
    claim(CONST, "1", "Const1", "CONSTANT")
    world = make_world()
    hub = DriftHub(world, pkg_rows())
    hub.on_export = lambda: world.save(RULE, "3", "dev.bob", "2026-11-24T12:01:00Z")
    r = await deploy(hub)
    assert r.deploy_state == "succeeded"
    assert set(shipped()) == {CONST}                                            # no row for the changed object
    assert claim_states() == [(RULE, "2", "claimed"), (CONST, "1", "shipped")]
    post = step(r, "post_export_read")
    rec = step(r, "record_shipped")
    assert post.status == "warning" and rec.status == "warning"
    assert rec.data["left_pending"][0]["uuid"] == RULE and "stays pending" in rec.data["left_pending"][0]["reason"]


async def test_a_failed_deploy_writes_no_shipped_rows_and_keeps_the_claims():
    claim(RULE, "2", "Rule1")
    hub = DriftHub(make_world(), pkg_rows(), overrides={"export_package": {"error": True, "message": "nope"}})
    r = await deploy(hub)
    assert r.deploy_state == "failed" and shipped() == {}
    assert claim_states() == [(RULE, "2", "claimed")]


async def test_a_deploy_that_ends_in_an_error_status_writes_nothing():
    claim(RULE, "2", "Rule1")
    hub = DriftHub(make_world(), pkg_rows(), overrides={"poll_deployment_status": {
        "completed": True, "timed_out": False, "result": {"status": "COMPLETED_WITH_PUBLISH_ERRORS", "uuid": "d"}}})
    r = await deploy(hub)
    assert r.deploy_state == "failed" and shipped() == {} and claim_states() == [(RULE, "2", "claimed")]


async def test_a_needs_attention_inspection_writes_nothing():
    claim(RULE, "2", "Rule1")
    hub = DriftHub(make_world(), pkg_rows())
    hub.inspect_seq = [{"status": "COMPLETED", "summary": {"problems": {"totalErrors": 1, "errors": [
        {"errorMessage": "Missing precedent", "objectUuid": "not-in-inventory"}]}}}]
    r = await deploy(hub)
    assert r.deploy_state == "needs_attention" and shipped() == {} and claim_states() == [(RULE, "2", "claimed")]


async def test_a_ledger_that_cannot_be_written_never_fails_a_succeeded_deploy(monkeypatch):
    claim(RULE, "2", "Rule1")

    def broken(self, *args, **kw):
        raise RuntimeError("disk full")

    monkeypatch.setattr(Ledger, "ship", broken)
    r = await deploy(DriftHub(make_world(), pkg_rows()))
    assert r.deploy_state == "succeeded" and "disk full" in step(r, "record_shipped").detail


async def test_a_dry_run_report_with_no_package_uuid_writes_nothing():
    r = _report(application_uuid=APP_ID, package_uuid=None)
    hub = DriftHub(make_world(), pkg_rows())
    with pytest.raises(Exception):
        await a.DeploymentWorkflow(hub).run(r, ENV_NAME)
    assert shipped() == {}


# --------------------------------------------------------------------------- #
# The pure helpers
# --------------------------------------------------------------------------- #
def test_find_drift_compares_numerically_and_ignores_older_or_equal():
    now = {"u": TokenRead("u", "U", "CONSTANT", token="10", saved_by="bob", saved_on=WHEN,
                          recent=[{"token": "10", "saved_by": "bob", "saved_on": None},
                                  {"token": "9", "saved_by": "ann", "saved_on": None}])}
    assert find_drift({"u": ["9"]}, now)[0]["new_versions"][0]["token"] == "10"      # 10 is newer than 9
    assert find_drift({"u": ["10"]}, now) == [] and find_drift({"u": ["11"]}, now) == []
    assert find_drift({"u": [None]}, now) == []                                          # a draft-only claim has no token


def test_verified_rows_need_identical_reads_on_both_sides():
    pre = {"a": TokenRead("a", "A", "CONSTANT", token="1"), "b": TokenRead("b", "B", "CONSTANT", token="1"),
           "c": TokenRead("c", "C", "CONSTANT", error="x")}
    post = {"a": TokenRead("a", "A", "CONSTANT", token="1"), "b": TokenRead("b", "B", "CONSTANT", token="2"),
            "c": TokenRead("c", "C", "CONSTANT", error="x"), "d": TokenRead("d", "D", "CONSTANT", token="1")}
    rows, left = verified_rows(pre, post)
    assert [r["object_uuid"] for r in rows] == ["a"] and rows[0]["token"] == "1"
    assert sorted(x["uuid"] for x in left) == ["b", "c", "d"]


# --------------------------------------------------------------------------- #
# The endpoint passes accept_drift on
# --------------------------------------------------------------------------- #
def test_the_deploy_endpoint_hands_accept_drift_to_the_workflow(monkeypatch):
    from fastapi.testclient import TestClient

    seen: list[dict] = []

    async def fake_run(report, target_env, **kw):
        seen.append(kw)
        report.deploy_state = "succeeded"
        return report

    async def fake_hub(server, tool, arguments=None, **kw):
        assert tool == "list_environments"
        return {"environments": ["source", "target"]}

    monkeypatch.setattr(a.deployment, "run", fake_run)
    monkeypatch.setattr(a.hub, "call", fake_hub)
    r = a.RunReport(run_id="run-X", ticket_id="APP-1", jira_status="ready for test", target_env="target",
                    state="succeeded", package_uuid="pkg-1", application_uuid=APP_ID)
    a.store._runs[r.run_id] = r
    a.store._order.append(r.run_id)
    client = TestClient(a.app)
    resp = client.post("/runs/run-X/deploy?sync=true", json={"target_env": ENV_NAME, "accept_drift": [RULE]})
    assert resp.status_code == 200, resp.text
    assert seen[-1]["accept_drift"] == [RULE]
    resp = client.post("/runs/run-X/deploy?sync=true", json={"target_env": ENV_NAME})
    assert resp.status_code == 200 and "accept_drift" not in seen[-1]          # old callers see the old call
