"""Plain-text error answers from the Dev MCP.

On plugin 26.6.110 some tool failures come back as an ordinary text result, not
through the MCP error flag (verified live, read-only, on 2026-11-25):

    listObjects(lastModifiedFrom="2026-11-24T00:00:00Z")
        -> "Invalid lastModifiedFrom: '...'. Expected an ISO date (yyyy-MM-dd)."
    listObjectVersions(<object with no history>)
        -> "No version history available for ...: object not found, ..."

`appian_mcp_client.parse_tool_result` only raises for text that starts with
"API error (HTTP" and similar, so these reach callers as a `str`. Every place
below must treat that string as an error, never as an empty result.
"""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from appian_mcp_client import McpToolError, McpUnexpectedResponseError, require_dict
from evidence_support import (
    ADMIN, APP, ENV, FakeCdt, World, config, ctx_for, dt, evidence_hub, ledger_in, pt_world, ver,
)
from picker_evidence import EvidenceError, discover_pending, scan_objects
from picking_support import (
    PROJECT, PT_APP_UUID, PT_CREATE_PROJECT, PT_CREATE_TASK, PT_DASHBOARD, PT_TESTTT,
    ScriptedHub, make_payload, make_report, pt_hub, pt_inventory, selected_seed,
)

BAD_DATE = "Invalid lastModifiedFrom: '2026-11-24T00:00:00Z'. Expected an ISO date (yyyy-MM-dd)."
NO_HISTORY = ("No version history available for X: object not found, type could not be determined, "
              "or the type does not support version history (e.g. groups, folders).")
SERVER_TEXT = "Internal server error"


# --------------------------------------------------------------------------- #
# The shared helper
# --------------------------------------------------------------------------- #
def test_require_dict_passes_objects_through():
    value = {"items": []}
    assert require_dict(value, tool="listObjects") is value


@pytest.mark.parametrize("value", [BAD_DATE, "", "   ", None, [], ["a"], 3])
def test_require_dict_raises_a_typed_tool_error_for_anything_else(value):
    with pytest.raises(McpUnexpectedResponseError) as err:
        require_dict(value, tool="listObjects", server="appian-devmcp")
    assert isinstance(err.value, McpToolError)               # existing handlers still catch it
    assert err.value.tool == "listObjects" and err.value.server == "appian-devmcp"
    assert err.value.body == value


def test_the_error_message_carries_the_text():
    with pytest.raises(McpUnexpectedResponseError) as err:
        require_dict(BAD_DATE, tool="listObjects")
    assert "yyyy-MM-dd" in str(err.value) and "returned text instead of an object" in str(err.value)


# --------------------------------------------------------------------------- #
# Evidence: scan_objects, _load_versions, _evaluate_cdt
# --------------------------------------------------------------------------- #
@pytest.fixture
def ledger(tmp_path):
    led = ledger_in(tmp_path)
    led.set_baseline(APP, ENV, dt("2026-11-20T00:00:00Z"))
    return led


async def test_scan_objects_raises_on_plain_text_instead_of_returning_nothing():
    hub = evidence_hub(pt_world(), listObjects=BAD_DATE)
    with pytest.raises(McpUnexpectedResponseError) as err:
        await scan_objects(ctx_for(hub), APP, None)
    assert "yyyy-MM-dd" in str(err.value)


async def test_scan_objects_raises_on_a_dict_without_items():
    hub = evidence_hub(pt_world(), listObjects={"unexpected": True})
    with pytest.raises(EvidenceError):
        await scan_objects(ctx_for(hub), APP, None)


async def test_discover_pending_fails_loudly_when_the_scan_is_plain_text(ledger):
    hub = evidence_hub(pt_world(), listObjects=BAD_DATE)
    with pytest.raises(McpUnexpectedResponseError):
        await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                               inventory=pt_inventory())


def _no_history_world():
    w = World()
    w.add("cs-1", "S_System", "CONNECTED_SYSTEM", [], lmo="2026-11-24 09:00:00.000", lmb="dev.alice")
    w.add("cs-0", "S_Old", "CONNECTED_SYSTEM", [], lmo="2026-11-10 09:00:00.000", lmb="dev.alice")
    w.add("i-1", "S_Iface", "INTERFACE", [ver("1", ADMIN, "2026-11-24T10:00:00+00:00")])
    inv = {"cs-1": {"name": "S_System", "type": "CONNECTED_SYSTEM"},
           "cs-0": {"name": "S_Old", "type": "CONNECTED_SYSTEM"},
           "i-1": {"name": "S_Iface", "type": "INTERFACE"}}
    return w, inv


async def test_plain_text_no_history_falls_back_to_last_modified_and_records_it(ledger):
    world, inv = _no_history_world()

    def versions(args):
        if args["uuid"].startswith("cs-"):
            return NO_HISTORY.replace("X", args["uuid"])      # the live plain-text answer
        return world.list_versions(args)

    hub = evidence_hub(world, listObjectVersions=versions)
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=inv)
    by = result.by_uuid()
    assert by["cs-1"].source == "no_history" and by["cs-1"].basis == "no_history"
    assert by["cs-1"].pending[0].saved_on == dt("2026-11-24T09:00:00Z")
    assert by["cs-1"].pending[0].saved_by == "dev.alice"
    assert "No version history available" in by["cs-1"].detail["reason"]
    assert "cs-0" not in by                                   # scanned out by date, never read
    assert by["i-1"].source == "versions"                     # normal objects are unaffected
    assert [f["uuid"] for f in result.history_fallbacks] == ["cs-1"]
    assert result.history_fallbacks[0]["last_modified_on"] == "2026-11-24T09:00:00+00:00"
    assert result.to_dict()["history_fallbacks"] == result.history_fallbacks


async def test_no_history_fallback_respects_the_shipped_time(ledger):
    world, inv = _no_history_world()
    ledger.record_shipped(APP, ENV, "cs-1", None, shipped_at=dt("2026-11-24T10:00:00Z"))
    hub = evidence_hub(world, listObjectVersions=lambda args: NO_HISTORY)
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=inv)
    assert "cs-1" not in result.by_uuid()                     # shipped after its last change
    assert "cs-1" in {f["uuid"] for f in result.history_fallbacks}   # the fallback is still recorded


async def test_a_versions_dict_without_a_versions_list_also_falls_back(ledger):
    world, inv = _no_history_world()
    hub = evidence_hub(world, listObjectVersions={"uuid": "x", "total": 0})
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=inv)
    assert {f["uuid"] for f in result.history_fallbacks} == {"cs-1", "i-1"}


async def test_plain_text_cdt_answer_is_an_unreadable_warning(ledger):
    cdt = "{urn:com:appian:types:S}S_Order"
    world = World()
    world.cdts[cdt] = FakeCdt(cdt, "v-1", "2026-11-24T10:00:00+00:00")
    hub = evidence_hub(world, getCustomDataType="Custom data type lookup failed")
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory={cdt: {"name": "S_Order", "type": "DATA_TYPE", "typeReference": cdt}})
    assert result.objects == []
    assert result.warnings[0]["code"] == "cdt_unreadable"
    assert "returned text" in result.warnings[0]["message"]


async def test_shadow_step_records_the_no_history_fallback_as_a_warning(tmp_path, monkeypatch):
    world = pt_world()
    world.add("cs-1", "S_System", "CONNECTED_SYSTEM", [], lmo="2026-11-24 09:00:00.000")
    inv_items = pt_hub().responses["listApplicationObjects"]({})
    inv_items["connectedSystems"] = {"total": 1, "items": [{"uuid": "cs-1", "name": "S_System"}]}

    def versions(args):
        return NO_HISTORY if args["uuid"] == "cs-1" else world.list_versions(args)

    hub = evidence_hub(world, listObjectVersions=versions, listApplicationObjects=inv_items)
    monkeypatch.setattr(a, "PICKER_DB_PATH", str(tmp_path / "state" / "picker.db"))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=dt("2026-11-20T00:00:00Z")))
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", True)
    report = make_report()
    await a.PackagingWorkflow(hub).run(make_payload(["I changed the Project record type"]), report, dry_run=True)
    step = next(s for s in report.steps if s.name == "evidence_shadow")
    assert step.status == "warning"
    assert "no_version_history" in report.evidence["warnings"]
    assert step.data["pending"]["history_fallbacks"][0]["uuid"] == "cs-1"


# --------------------------------------------------------------------------- #
# Draft-only process models
# --------------------------------------------------------------------------- #
async def test_draft_only_process_model_gets_the_will_not_ship_warning(ledger):
    world = pt_world()
    # PT Create Project: published 2.0 on 2026-10-29, then an unpublished draft. The
    # draft does not move lastModifiedOn, so discovery never lists it.
    world.save(PT_CREATE_PROJECT, "", ADMIN, "2026-11-24T15:00:00+00:00", draft=True)
    hub = evidence_hub(world)
    ctx = ctx_for(hub)
    result = await discover_pending(ctx, ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=pt_inventory())
    assert PT_CREATE_PROJECT not in result.by_uuid()          # not pending: the draft will not ship
    warning = next(w for w in result.draft_warnings if w["uuid"] == PT_CREATE_PROJECT)
    assert warning["code"] == "draft_not_shipped" and warning["found_by"] == "draft_check"
    assert "will NOT ship" in warning["message"]
    assert warning["draft_saved_on"] == "2026-11-24T15:00:00+00:00"


async def test_draft_check_reads_each_process_model_once_and_skips_ones_already_read(ledger):
    hub = evidence_hub(pt_world())
    ctx = ctx_for(hub)
    result = await discover_pending(ctx, ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=pt_inventory())
    reads = [args["uuid"] for args in hub.args_for("listObjectVersions")]
    pms = {PT_CREATE_PROJECT, PT_CREATE_TASK, "0002f0c1-0f27-8000-f9e5-7f0000014e7a", PT_TESTTT}
    assert len(reads) == len(set(reads))                       # nothing is read twice
    assert pms <= set(reads)                                   # every process model was looked at
    # PT_testtt and PT_revan_test were candidates (read by discovery); the two older models were not.
    assert result.draft_checks == 2
    # PT_testtt's warning is from discovery, and not duplicated by the draft check.
    assert [w["found_by"] for w in result.draft_warnings if w["uuid"] == PT_TESTTT] == ["discovery"]
    assert hub.max_in_flight == 1


async def test_draft_check_ignores_models_without_drafts_and_never_published_ones(ledger):
    world = pt_world()
    world.add("pm-new", "S_New", "PROCESS_MODEL", [ver("", ADMIN, "2026-10-01T10:00:00+00:00", draft=True)],
              lmo="2026-10-01 10:00:00.000")
    inv = {**pt_inventory(), "pm-new": {"name": "S_New", "type": "PROCESS_MODEL"}}
    hub = evidence_hub(world)
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=inv)
    assert {w["uuid"] for w in result.draft_warnings} == {PT_TESTTT}


async def test_draft_older_than_the_published_version_is_not_a_warning(ledger):
    world = pt_world()
    world.save(PT_CREATE_TASK, "", ADMIN, "2026-10-29T14:14:43+00:00", draft=True)   # before 2.0 at 14:14:43.864
    hub = evidence_hub(world)
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=pt_inventory())
    assert PT_CREATE_TASK not in {w["uuid"] for w in result.draft_warnings}


async def test_draft_check_plain_text_answer_is_a_warning_not_a_crash(ledger):
    world = pt_world()

    def versions(args):
        return NO_HISTORY if args["uuid"] == PT_CREATE_TASK else world.list_versions(args)

    hub = evidence_hub(world, listObjectVersions=versions)
    result = await discover_pending(ctx_for(hub), ledger, config(), app_uuid=APP, app_name=None, env=ENV,
                                    inventory=pt_inventory())
    failed = [w for w in result.warnings if w["code"] == "draft_check_failed"]
    assert [w["uuid"] for w in failed] == [PT_CREATE_TASK]


# --------------------------------------------------------------------------- #
# Packaging (the audit fixes)
# --------------------------------------------------------------------------- #
async def test_list_applications_plain_text_is_an_error_not_application_not_found():
    hub = pt_hub(listApplications=SERVER_TEXT)
    report = make_report()
    with pytest.raises(McpUnexpectedResponseError):
        await a.PackagingWorkflow(hub).run(make_payload(["I changed the Project record type"]), report, dry_run=True)
    assert report.error_code == "mcp_tool_error" and report.http_status == 502


async def test_global_name_search_plain_text_is_an_error_not_no_such_object():
    hub = ScriptedHub({"listObjects": SERVER_TEXT})
    with pytest.raises(McpUnexpectedResponseError):
        await a.PackagingWorkflow(hub)._resolve_one(a.ObjectRef(name="S_Test"), pt_inventory())


async def test_global_name_search_plain_text_not_found_still_reports_unresolved():
    # _step_resolve_seeds keeps its behavior for not-found text.
    hub = ScriptedHub({"listObjects": "Object not found"})
    report = make_report()
    with pytest.raises(a.ObjectsNotFoundError):
        await a.PackagingWorkflow(hub)._step_resolve_seeds([a.ObjectRef(name="S_Test")], pt_inventory(), report)
    assert "not found in Appian" in report.unresolved[0].error


async def test_cdt_seed_check_plain_text_says_it_could_not_check():
    hub = ScriptedHub({"getCustomDataType": SERVER_TEXT})
    got = await a.PackagingWorkflow(hub)._resolve_one(
        a.ObjectRef(uuid="{urn:com:appian:types:X}Y"), pt_inventory())
    assert isinstance(got, a.UnresolvedSeed) and got.error.startswith("could not check this data type")


async def test_dependents_plain_text_is_reported_not_read_as_no_dependents():
    hub = pt_hub(getObjectDependents=SERVER_TEXT)
    report = make_report(application_uuid=PT_APP_UUID)
    selected = await a.PackagingWorkflow(hub)._step_expand(
        make_payload(["x"]), selected_seed(PROJECT, "Project", "RECORD_TYPE"), pt_inventory(), report)
    assert list(selected) == [PROJECT]
    step = report.steps[-1]
    assert step.status == "warning"
    assert "returned text instead of an object" in step.issues[0]["error"]
    assert isinstance(step.data, list)


async def test_validation_plain_text_is_not_a_clean_pass():
    hub = pt_hub(validateDesignObject=SERVER_TEXT)
    report = make_report()
    await a.PackagingWorkflow(hub).run(make_payload(["x"], objects=["PT_Dashboard"], expand_dependencies=False),
                                       report, dry_run=True)
    validation = next(s for s in report.selected if s.uuid == PT_DASHBOARD).validation
    assert validation["skipped"] is True and SERVER_TEXT in validation["reason"]
    assert "hasErrors" not in validation


async def test_add_package_objects_plain_text_fails_the_run():
    hub = pt_hub(addPackageObjects=SERVER_TEXT)
    report = make_report()
    with pytest.raises(a.PackagingError) as err:
        await a.PackagingWorkflow(hub).run(make_payload(["x"], objects=["PT_Dashboard"], expand_dependencies=False),
                                           report)
    assert "did not confirm the objects" in str(err.value)
    assert report.package_uuid == "pkg-new" and report.state == "failed"


async def test_deploy_autofix_add_plain_text_raises_instead_of_assuming_success():
    from test_deploy import StubHub, _errors, _report

    hub = StubHub(inspect_seq=[_errors("u-1")], inventory={"u-1": {"name": "Customer", "type": "RECORD_TYPE"}},
                  overrides={"addPackageObjects": SERVER_TEXT})
    report = _report()
    with pytest.raises(a.DeploymentError) as err:
        await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=True)
    assert "did not confirm the objects" in str(err.value)
    assert report.deploy_state == "failed" and "deploy_package" not in hub.calls
    assert not any(o.uuid == "u-1" and o.origin == "dependent" for o in report.selected)


async def test_inventory_listing_plain_text_is_an_incomplete_inventory():
    hub = ScriptedHub({"listApplicationObjects": SERVER_TEXT})
    with pytest.raises(a.InventoryIncompleteError):
        await a.PackagingWorkflow(hub)._load_inventory(PT_APP_UUID)


async def test_inventory_page_plain_text_is_an_incomplete_inventory():
    listing = {key: {"total": 0, "items": []} for key in a.APP_INVENTORY_KEYS}
    listing["interfaces"] = {"truncated": True, "total": 250}
    hub = ScriptedHub({"listApplicationObjects": listing, "listInterfaces": SERVER_TEXT})
    with pytest.raises(a.InventoryIncompleteError):
        await a.PackagingWorkflow(hub)._load_inventory(PT_APP_UUID)


# --------------------------------------------------------------------------- #
# Contract check
# --------------------------------------------------------------------------- #
async def test_contract_check_reports_a_plain_text_rejection_as_rejected():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import devmcp_contract_check as cc
    from test_contract_check import check, contract_hub

    world = pt_world()

    def live_like(args):
        frm = args.get("lastModifiedFrom")
        if frm is not None and "T" in str(frm):
            return BAD_DATE                                     # plain text, exactly as 26.6.110 does
        return world.list_objects(args)

    results = await check(contract_hub(world, listObjects=live_like))
    r = results["listObjects.date_only_filter"]
    assert r.status == cc.PASS and "plain text" in r.detail


async def test_contract_check_treats_plain_text_cdt_history_as_no_history():
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import devmcp_contract_check as cc
    from test_contract_check import CDT, check, contract_hub

    world = pt_world()
    world.cdts[CDT] = FakeCdt(CDT, "v-1", "2026-11-24T10:00:00+00:00")

    def versions(args):
        return NO_HISTORY if args["uuid"].startswith("{") else world.list_versions(args)

    results = await check(contract_hub(world, listObjectVersions=versions))
    assert results["customDataType.has_no_version_history"].status == cc.PASS
