"""Dry-run mode: pick and validate like a real run, create nothing.

The contract under test: a dry run never calls createPackage (or any other
Dev MCP tool that changes Appian), reports the picks it would have packaged,
and cannot be deployed. Phase 1 has no ledger, so "no ledger or claim writes"
holds trivially; the read-only guard is what keeps it true as steps are added.
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from picking_support import (
    PROJECT,
    PT_APP_UUID,
    PT_DASHBOARD,
    PT_PROJECTLIST,
    TASK,
    make_payload,
    make_report,
    mutating_dev_calls,
    pt_hub,
)

TICKET_TEXT = ["I changed the Project record type by adding a region field."]
EXPECTED_PICKS = {PROJECT, PT_PROJECTLIST, PT_DASHBOARD, TASK}


# --------------------------------------------------------------------------- #
# Workflow level
# --------------------------------------------------------------------------- #
async def test_dry_run_returns_current_picks_and_creates_no_package():
    hub = pt_hub()
    report = make_report()
    await a.PackagingWorkflow(hub).run(make_payload(TICKET_TEXT), report, dry_run=True)

    assert report.state == "succeeded" and report.dry_run is True
    assert {s.uuid for s in report.selected} == EXPECTED_PICKS
    assert report.package_uuid is None and report.package_name is None
    assert "createPackage" not in hub.tools() and "addPackageObjects" not in hub.tools()
    assert mutating_dev_calls(hub) == []

    steps = {s.name: s for s in report.steps}
    assert list(steps) == [
        "read_ticket", "resolve_application", "infer_objects_from_text",
        "expand_dependencies", "validate_objects", "create_package", "check_target_env",
    ]
    package_step = steps["create_package"]
    assert package_step.status == "skipped"
    assert package_step.data["dry_run"] is True
    assert package_step.data["package_name"] == "APP-4242 Auto Package"
    assert {o["uuid"] for o in package_step.data["objects"]} == EXPECTED_PICKS
    # Validation still ran on every pick (validateDesignObject is read-only).
    assert len(hub.args_for("validateDesignObject")) == len(EXPECTED_PICKS)


async def test_real_run_with_the_same_ticket_still_creates_the_package():
    hub = pt_hub()
    report = make_report()
    await a.PackagingWorkflow(hub).run(make_payload(TICKET_TEXT), report)

    assert report.dry_run is False and report.package_uuid == "pkg-new"
    assert hub.args_for("createPackage")[0]["appUuid"] == PT_APP_UUID
    attached = hub.args_for("addPackageObjects")[0]["objects"]
    assert {o["uuid"] for o in attached} == EXPECTED_PICKS


async def test_dry_run_with_named_seeds():
    hub = pt_hub()
    report = make_report()
    payload = make_payload(["x"], objects=["PT_Dashboard"], expand_dependencies=False)
    await a.PackagingWorkflow(hub).run(payload, report, dry_run=True)
    assert [s.uuid for s in report.selected] == [PT_DASHBOARD]
    assert mutating_dev_calls(hub) == []


async def test_dry_run_failure_is_reported_like_a_real_run():
    hub = pt_hub()
    report = make_report()
    with pytest.raises(a.ObjectsNotInferredError):
        await a.PackagingWorkflow(hub).run(make_payload(["Refactored the login page"]), report, dry_run=True)
    assert report.state == "failed" and report.error_code == "objects_not_inferred"
    assert report.dry_run is True
    assert mutating_dev_calls(hub) == []


# --------------------------------------------------------------------------- #
# The read-only guard
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("tool", [
    "createPackage", "addPackageObjects", "deletePackage", "updateInterface",
    "removePackageObjects", "testProcessModel", "insertRecordData", "logout",
])
async def test_guard_refuses_mutating_tools_before_they_reach_the_hub(tool):
    hub = pt_hub()
    wf = a.PackagingWorkflow(hub)
    token = a._DRY_RUN.set(True)
    try:
        with pytest.raises(a.DryRunViolation):
            await wf._dev(tool, {})
    finally:
        a._DRY_RUN.reset(token)
    assert hub.calls == []


@pytest.mark.parametrize("tool", ["getObjectDependents", "listApplicationObjects", "validateDesignObject",
                                  "list_environments"])
def test_read_only_tools_are_allowed(tool):
    assert a.is_read_only_tool(tool)


@pytest.mark.parametrize("tool", ["export_package", "deploy_package", "inspect_package"])
async def test_guard_also_covers_deployment_mcp_calls(tool):
    hub = pt_hub()
    wf = a.PackagingWorkflow(hub)
    token = a._DRY_RUN.set(True)
    try:
        with pytest.raises(a.DryRunViolation):
            await wf._call(a.DEPLOY_MCP, tool, {})
    finally:
        a._DRY_RUN.reset(token)
    assert hub.calls == []


async def test_guard_trips_if_a_step_tries_to_create_during_a_dry_run(monkeypatch):
    # Simulate a future regression: a step that ignores the flag and calls the
    # real package step. The guard must stop createPackage anyway.
    hub = pt_hub()
    wf = a.PackagingWorkflow(hub)
    real_package_step = wf._step_package

    async def regressed_step(payload, report):
        await real_package_step(payload, {}, report)

    monkeypatch.setattr(wf, "_step_check_target_env", regressed_step)
    report = make_report()
    with pytest.raises(a.DryRunViolation):
        await wf.run(make_payload(TICKET_TEXT), report, dry_run=True)
    assert "createPackage" not in hub.tools()
    assert report.state == "failed" and report.error_code == "dry_run_violation"


async def test_dry_run_flag_does_not_leak_into_later_runs():
    hub = pt_hub()
    wf = a.PackagingWorkflow(hub)
    await wf.run(make_payload(TICKET_TEXT), make_report(), dry_run=True)
    assert a._DRY_RUN.get() is False
    real = make_report(run_id="run-real")
    await wf.run(make_payload(TICKET_TEXT), real)
    assert real.package_uuid == "pkg-new"


async def test_concurrent_dry_and_real_runs_are_isolated():
    hub = pt_hub()
    flags: list[tuple[bool, str]] = []  # (dry-run flag seen by the calling task, tool)
    scripted_call = hub.call

    async def recording_call(server, tool, arguments=None, **kw):
        flags.append((a._DRY_RUN.get(), tool))
        return await scripted_call(server, tool, arguments, **kw)

    hub.call = recording_call
    wf = a.PackagingWorkflow(hub)
    dry, real = make_report(run_id="dry"), make_report(run_id="real")
    await asyncio.gather(
        wf.run(make_payload(TICKET_TEXT), dry, dry_run=True),
        wf.run(make_payload(TICKET_TEXT), real),
    )
    seen = [flag for flag, _ in flags]
    # The runs really interleaved: the dry run was still calling after the real
    # run had started, so a shared flag would have leaked between them.
    assert seen.index(False) < len(seen) - 1 - seen[::-1].index(True)
    assert dry.package_uuid is None and dry.dry_run is True
    assert real.package_uuid == "pkg-new" and real.dry_run is False
    assert [flag for flag, tool in flags if tool == "createPackage"] == [False]


# --------------------------------------------------------------------------- #
# HTTP level
# --------------------------------------------------------------------------- #
def _webhook_body(comments=TICKET_TEXT, ticket_id="APP-4243"):
    return {
        "ticket_id": ticket_id,
        "status": "Ready for Test",
        "metadata": {"comments": comments, "target_env": "target", "application_name": "Project Tracker"},
    }


@pytest.fixture
def scripted(monkeypatch):
    hub = pt_hub()
    monkeypatch.setattr(a.hub, "call", hub.call)
    return hub


def test_webhook_dry_run_sync(scripted):
    client = TestClient(a.app)
    resp = client.post("/webhook/jira?sync=true&dry_run=true", json=_webhook_body())
    assert resp.status_code == 200
    run = resp.json()["run"]
    assert run["dry_run"] is True and run["state"] == "succeeded"
    assert run["package_uuid"] is None
    assert {s["uuid"] for s in run["selected"]} == EXPECTED_PICKS
    assert mutating_dev_calls(scripted) == []


def test_webhook_without_dry_run_is_unchanged(scripted):
    client = TestClient(a.app)
    resp = client.post("/webhook/jira?sync=true", json=_webhook_body(ticket_id="APP-4244"))
    assert resp.status_code == 200
    run = resp.json()["run"]
    assert run["dry_run"] is False and run["package_uuid"] == "pkg-new"


def test_a_dry_run_cannot_be_deployed(scripted):
    client = TestClient(a.app)
    run = client.post("/webhook/jira?sync=true&dry_run=true", json=_webhook_body(ticket_id="APP-4245")).json()["run"]
    resp = client.post(f"/runs/{run['run_id']}/deploy", json={"target_env": "target"})
    assert resp.status_code == 422
    assert "dry run" in resp.json()["detail"]


async def test_detached_dry_run_honours_the_flag(scripted):
    report = make_report(run_id="detached", dry_run=True)
    await a._run_detached(make_payload(TICKET_TEXT), report, dry_run=True)
    assert report.state == "succeeded" and report.package_uuid is None
    assert mutating_dev_calls(scripted) == []


def test_webhook_passes_dry_run_to_the_detached_task(scripted, monkeypatch):
    started: list[dict] = []

    def fake_run_detached(payload, report, *, dry_run=False):
        # Recorded when the webhook builds the task, before it runs.
        started.append({"dry_run": dry_run, "report_dry_run": report.dry_run})

        async def _noop():
            return None

        return _noop()

    monkeypatch.setattr(a, "_run_detached", fake_run_detached)
    client = TestClient(a.app)
    resp = client.post("/webhook/jira?dry_run=true", json=_webhook_body(ticket_id="APP-4246"))
    assert resp.status_code == 202
    assert "no package will be created" in resp.json()["message"]
    assert started == [{"dry_run": True, "report_dry_run": True}]
    assert a.store.get(resp.json()["run_id"]).dry_run is True


def test_run_report_default_keeps_the_old_contract():
    report = a.RunReport(run_id="r", ticket_id="APP-1", jira_status="x", target_env="target")
    assert report.model_dump()["dry_run"] is False
