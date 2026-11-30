"""Phase 5a: PICKER_MODE (off, shadow, v2) and the v2 dry run inside the orchestrator."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from diff_fixtures import diff_hub, diff_world
from evidence_support import config, dt
from picking_support import PT_REV, PT_REVC, make_payload, make_report, mutating_dev_calls

T1 = dt("2026-11-24T12:00:00Z")
BASELINE = dt("2026-11-20T00:00:00Z")
LEGACY_SELECTED_KEYS = {"uuid", "name", "type", "origin", "reason", "depth", "confidence", "validation"}


@pytest.fixture
def env(monkeypatch, tmp_path):
    world = diff_world()
    hub = diff_hub(world)
    monkeypatch.setattr(a.hub, "call", hub.call)
    monkeypatch.setattr(a, "PICKER_DB_PATH", str(tmp_path / "state" / "picker.db"))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=BASELINE))
    monkeypatch.setattr(a, "PICKER_MODE", None)
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", False)
    monkeypatch.setattr(a, "PICKER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(a, "_utcnow", lambda: T1)
    return type("Env", (), {"world": world, "hub": hub, "mp": monkeypatch, "db": tmp_path / "state" / "picker.db"})


async def run(env, *, mode=None, alias=False, dry_run=True, objects=("PT_rev",), comments=("Changed the constant.",), **meta):
    env.mp.setattr(a, "PICKER_MODE", mode)
    env.mp.setattr(a, "PICKER_V2_EVIDENCE", alias)
    report = make_report()
    payload = make_payload(list(comments), objects=list(objects) if objects else None, **meta)
    payload.timestamp = T1
    await a.PackagingWorkflow(env.hub).run(payload, report, dry_run=dry_run)
    return report


def strip_times(value):
    if isinstance(value, dict):
        return {k: strip_times(v) for k, v in value.items() if k not in ("started_at", "finished_at")}
    if isinstance(value, list):
        return [strip_times(v) for v in value]
    return value


def step(report, name):
    return next((s for s in report.steps if s.name == name), None)


def picks(report):
    return [s.model_dump() for s in report.selected]


# --------------------------------------------------------------------------- #
# The setting
# --------------------------------------------------------------------------- #
def test_the_setting_is_read_case_insensitively_and_a_typo_fails_loudly():
    assert a._read_picker_mode(None) is None and a._read_picker_mode("  ") is None
    assert [a._read_picker_mode(v) for v in ("off", " Shadow ", "V2")] == ["off", "shadow", "v2"]
    with pytest.raises(ValueError, match="PICKER_MODE must be one of off, shadow, v2"):
        a._read_picker_mode("v3")


def test_the_default_is_off_and_the_old_flag_is_an_alias_for_shadow(monkeypatch):
    monkeypatch.setattr(a, "PICKER_MODE", None)
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", False)
    assert a.picker_mode() == "off"
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", True)
    assert a.picker_mode() == "shadow"
    monkeypatch.setattr(a, "PICKER_MODE", "off")                       # an explicit mode wins over the alias
    assert a.picker_mode() == "off"
    monkeypatch.setattr(a, "PICKER_MODE", "v2")
    assert a.picker_mode() == "v2"


def test_the_environment_variables_are_read_at_startup():
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    code = "import appian_webhook_server as a; print(a.picker_mode())"
    clean = {k: v for k, v in os.environ.items() if k not in ("PICKER_MODE", "PICKER_V2_EVIDENCE")}

    def mode(**extra):
        out = subprocess.run([sys.executable, "-c", code], cwd=root, env={**clean, **extra}, capture_output=True,
                             text=True, timeout=60)
        return out.stdout.strip().splitlines()[-1]

    assert mode() == "off"
    assert mode(PICKER_V2_EVIDENCE="true") == "shadow"
    assert mode(PICKER_MODE="v2") == "v2"
    assert mode(PICKER_MODE="off", PICKER_V2_EVIDENCE="true") == "off"


# --------------------------------------------------------------------------- #
# off is legacy, shadow is legacy plus evidence
# --------------------------------------------------------------------------- #
async def test_off_mode_is_identical_to_legacy_and_adds_nothing_to_the_output(env):
    legacy = await run(env)                                             # nothing set: the default
    off = await run(env, mode="off")
    assert strip_times(json.loads(off.model_dump_json())) == strip_times(json.loads(legacy.model_dump_json()))
    dumped = off.model_dump()
    assert "proposal" not in dumped and dumped["evidence"] is None
    assert all(set(s) == LEGACY_SELECTED_KEYS for s in dumped["selected"])
    assert [s.name for s in off.steps] == [s.name for s in legacy.steps]
    assert [s.name for s in off.steps][-3:] == ["validate_objects", "create_package", "check_target_env"]
    assert step(off, "evidence_shadow") is None and step(off, "decide_tiers") is None
    assert "listObjects" not in env.hub.tools() and not env.db.exists()


async def test_off_mode_still_fails_the_old_way_when_the_ticket_names_nothing(env):
    with pytest.raises(a.ObjectsNotInferredError):
        await run(env, mode="off", objects=(), comments=("Something unrelated entirely.",))


async def test_shadow_mode_picks_are_identical_and_equal_to_the_old_flag(env):
    off = await run(env, mode="off")
    shadow = await run(env, mode="shadow")
    alias = await run(env, alias=True)
    assert picks(shadow) == picks(off) == picks(alias)
    assert [s.name for s in shadow.steps] == [s.name for s in alias.steps]
    assert step(shadow, "evidence_shadow") is not None and shadow.evidence is not None
    assert strip_times(shadow.evidence) == strip_times(alias.evidence)
    assert step(shadow, "decide_tiers") is None and "proposal" not in shadow.model_dump()


# --------------------------------------------------------------------------- #
# v2 is a dry run only in Phase 5a
# --------------------------------------------------------------------------- #
async def test_a_real_run_in_v2_mode_is_no_longer_refused(env):
    # Phase 5b: this ticket has review items, so the run stops at the review gate (it is not refused)
    report = await run(env, mode="v2", dry_run=False)
    assert report.state == "needs_review" and report.error_code is None and report.http_status == 200
    from picker_ledger import Ledger

    assert "createPackage" not in env.hub.tools() and Ledger(env.db).table_counts()["claims"] == 0   # nothing created or claimed
    assert not hasattr(a, "V2NeedsDryRunError")


def test_the_webhook_runs_a_real_v2_run_to_the_review_gate(env):
    env.mp.setattr(a, "PICKER_MODE", "v2")
    body = {"ticket_id": "APP-9", "status": "Ready for Test", "timestamp": "2026-11-24T12:00:00Z",
            "metadata": {"target_env": "target", "application_name": "Project Tracker", "comments": ["x"],
                         "appian_objects_to_package": ["PT_rev"]}}
    resp = TestClient(a.app).post("/webhook/jira?sync=true", json=body)
    assert resp.status_code == 200 and resp.json()["action"] == "completed"
    assert resp.json()["run"]["state"] == "needs_review" and resp.json()["run"]["proposal"]["review"]
    assert "createPackage" not in env.hub.tools()


def test_the_webhook_still_runs_a_v2_dry_run(env):
    env.mp.setattr(a, "PICKER_MODE", "v2")
    client = TestClient(a.app)
    resp = client.post("/webhook/jira?sync=true&dry_run=true", json={
        "ticket_id": "APP-9", "status": "Ready for Test", "timestamp": "2026-11-24T12:00:00Z",
        "metadata": {"target_env": "target", "application_name": "Project Tracker", "comments": ["x"],
                     "appian_objects_to_package": ["PT_rev"]}})
    assert resp.status_code == 200
    run_json = resp.json()["run"]
    assert run_json["dry_run"] is True and run_json["package_uuid"] is None
    assert set(run_json["proposal"]) >= {"auto", "review", "excluded", "conflicts"}


async def test_a_v2_dry_run_stops_after_the_tiers_and_creates_nothing(env):
    report = await run(env, mode="v2")
    assert report.state == "succeeded" and report.dry_run and report.package_uuid is None
    assert [s.name for s in report.steps][-2:] == ["evidence_shadow", "decide_tiers"]
    assert step(report, "validate_objects") is None and step(report, "create_package") is None
    assert mutating_dev_calls(env.hub) == [] and "createPackage" not in env.hub.tools()
    assert not env.db.exists() and env.hub.max_in_flight == 1


async def test_the_proposal_has_auto_review_excluded_and_conflicts_each_with_reasons(env):
    report = await run(env, mode="v2")
    prop = report.proposal
    assert set(prop) >= {"auto", "review", "excluded", "conflicts", "warnings", "counts", "attribution_mode"}
    entries = {e["name"]: e for e in prop["auto"] + prop["review"] + prop["excluded"]}
    for e in entries.values():
        assert e["reason"] and e["signals"] and e["tier"] in ("auto", "review", "excluded")
        assert e["confidence"] in ("exact", "high", "medium", "low")
    assert entries["PT_rev"]["tier"] == "auto" and entries["PT_rev"]["confidence"] == "exact"
    assert entries["PT_revc"]["tier"] == "review" and entries["PT_revc"]["conflicts"]       # it also holds another's save
    for name in ("PT_testtt", "PT_revan_test"):                                       # scenario 11: test objects
        assert entries[name]["tier"] == "excluded" and "TEST_OBJECT_DENYLIST" in entries[name]["reason"]
    assert prop["conflicts"] and all(c["versions"] or c["kind"] == "foreign_precedent" for c in prop["conflicts"])
    assert step(report, "decide_tiers").data == prop and report.steps[-1].status == "warning"


async def test_in_v2_mode_the_picks_are_the_auto_objects_with_tier_signals_and_summary(env):
    report = await run(env, mode="v2")
    assert [s.name for s in report.selected] == [e["name"] for e in report.proposal["auto"]] == ["PT_rev"]
    (s,) = report.selected
    assert s.tier == "auto" and s.confidence == "exact" and s.origin == "seed" and s.signals and s.change_summary
    assert report.seeds == ["PT_rev"]
    dumped = report.model_dump()["selected"][0]
    assert {"tier", "signals", "change_summary"} <= set(dumped) and LEGACY_SELECTED_KEYS <= set(dumped)


async def test_v2_does_not_need_the_ticket_to_name_anything(env):
    report = await run(env, mode="v2", objects=(), comments=("Something unrelated entirely.",))
    assert report.state == "succeeded" and report.proposal["counts"]["review"] >= 1
    assert step(report, "infer_objects_from_text").status == "warning"
    assert "v2 continues on the change evidence" in step(report, "infer_objects_from_text").detail
    assert report.selected == [] or all(s.tier == "auto" for s in report.selected)


async def test_an_object_that_shipped_and_has_vanished_from_the_inventory_is_reviewed(env):
    from evidence_support import APP, ENV
    from picker_ledger import Ledger

    Ledger(env.db).record_shipped(APP, ENV, "gone-uuid-1", "3", shipped_at=dt("2026-11-22T10:00:00Z"))
    before = env.db.read_bytes()
    report = await run(env, mode="v2")
    gone = [e for e in report.proposal["review"] if e["uuid"] == "gone-uuid-1"]
    assert gone and "no longer in the application (deleted?)" in gone[0]["reason"]
    assert env.db.read_bytes() == before                                   # the dry run opened the ledger read-only


async def test_a_named_object_with_no_unshipped_changes_is_reviewed_not_packaged(env):
    report = await run(env, mode="v2", objects=("Customer",))
    entries = {e["name"]: e for e in report.proposal["review"]}
    assert entries["Customer"]["reason"] == "you named Customer but it has no unshipped changes"
    assert "Customer" not in [s.name for s in report.selected]


# --------------------------------------------------------------------------- #
# v2 fails loudly where shadow mode only warns
# --------------------------------------------------------------------------- #
async def test_a_cap_overflow_fails_the_run_in_v2_mode_as_package_too_large(env):
    with pytest.raises(a.PackageTooLargeError) as err:
        await run(env, mode="v2", objects=("PT_revc",), max_objects=1)
    assert err.value.code == "package_too_large" and "refusing to drop a required object" in str(err.value)
    assert err.value.details["needed"] == 2 and err.value.details["required"][0]["name"] == "PT_rev"


async def test_the_failed_run_reports_package_too_large_and_422(env):
    env.mp.setattr(a, "PICKER_MODE", "v2")
    report = make_report()
    payload = make_payload(["x"], objects=["PT_revc"], max_objects=1)
    payload.timestamp = T1
    with pytest.raises(a.PackageTooLargeError):
        await a.PackagingWorkflow(env.hub).run(payload, report, dry_run=True)
    assert report.state == "failed" and report.error_code == "package_too_large" and report.http_status == 422
    assert report.proposal is None and report.steps[-1].name == "evidence_shadow" and report.steps[-1].status == "failed"


def test_the_webhook_returns_422_package_too_large(env):
    env.mp.setattr(a, "PICKER_MODE", "v2")
    resp = TestClient(a.app).post("/webhook/jira?sync=true&dry_run=true", json={
        "ticket_id": "APP-9", "status": "Ready for Test", "timestamp": "2026-11-24T12:00:00Z",
        "metadata": {"target_env": "target", "application_name": "Project Tracker", "comments": ["x"],
                     "appian_objects_to_package": ["PT_revc"], "max_objects": 1}})
    assert resp.status_code == 422 and resp.json()["error_code"] == "package_too_large"


async def test_the_same_overflow_in_shadow_mode_is_only_a_warning(env):
    report = await run(env, mode="shadow", objects=("PT_revc",), max_objects=1)
    assert report.state == "succeeded" and step(report, "evidence_shadow").data["v2_plan_error"]["code"] == "precedent_cap_exceeded"


async def test_unreadable_evidence_fails_a_v2_run_but_not_a_shadow_run(env):
    env.hub.responses["listObjects"] = McpToolError("Internal server error", server=a.DEV_MCP, tool="listObjects")
    assert (await run(env, mode="shadow")).state == "succeeded"
    with pytest.raises(a.EvidenceUnavailableError) as err:
        await run(env, mode="v2")
    assert err.value.code == "evidence_unavailable" and err.value.http_status == 502


async def test_a_guard_violation_in_v2_mode_is_still_not_swallowed(env, monkeypatch):
    async def guard(*args, **kwargs):
        raise a.DryRunViolation("tried to write")

    monkeypatch.setattr(a, "discover_pending", guard)
    with pytest.raises(a.DryRunViolation):
        await run(env, mode="v2")


# --------------------------------------------------------------------------- #
# The report models
# --------------------------------------------------------------------------- #
def test_new_optional_fields_are_left_out_of_the_json_until_they_are_set():
    plain = a.SelectedObject(uuid="u").model_dump()
    assert set(plain) == LEGACY_SELECTED_KEYS
    rich = a.SelectedObject(uuid="u", tier="auto", signals=[{"source": "seed"}], change_summary={"x": 1}).model_dump()
    assert {"tier", "signals", "change_summary"} <= set(rich)
    assert "proposal" not in make_report().model_dump()
    assert make_report(proposal={"auto": []}).model_dump()["proposal"] == {"auto": []}
    assert "tier" not in json.loads(a.SelectedObject(uuid="u").model_dump_json())
