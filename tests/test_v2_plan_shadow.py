"""Phase 4 inside the orchestrator (SHADOW MODE): the v2 plan is recorded, picks never change."""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from diff_fixtures import diff_hub, diff_world
from evidence_support import ENV, config, dt
from picking_support import PT_REV, PT_REVC, make_payload, make_report, mutating_dev_calls

T1 = dt("2026-11-24T12:00:00Z")
BASELINE = dt("2026-11-20T00:00:00Z")
TICKET = ["Changed the PT_revc rule."]


@pytest.fixture
def env(monkeypatch, tmp_path):
    world = diff_world()
    hub = diff_hub(world)
    monkeypatch.setattr(a.hub, "call", hub.call)
    monkeypatch.setattr(a, "PICKER_DB_PATH", str(tmp_path / "state" / "picker.db"))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=BASELINE))
    monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", True)
    monkeypatch.setattr(a, "PICKER_TMP_DIR", str(tmp_path))
    monkeypatch.setattr(a, "_utcnow", lambda: T1)
    return type("Env", (), {"world": world, "hub": hub, "mp": monkeypatch, "db": tmp_path / "state" / "picker.db"})


async def run(env, *, dry_run=True, flag=True, **meta):
    env.mp.setattr(a, "PICKER_V2_EVIDENCE", flag)
    report = make_report()
    payload = make_payload(TICKET, objects=["PT_revc"], **meta)
    payload.timestamp = T1
    await a.PackagingWorkflow(env.hub).run(payload, report, dry_run=dry_run)
    return report


def step(report):
    return next((s for s in report.steps if s.name == "evidence_shadow"), None)


def picks(report):
    return [s.model_dump() for s in report.selected]


def v2(report):
    return step(report).data["v2_plan"]


async def test_the_v2_plan_is_recorded_in_the_step_data_and_the_run_evidence(env):
    report = await run(env)
    plan = v2(report)
    assert [r["name"] for r in plan["base"]] == ["PT_revc"]
    # PT_revc uses the pending constant PT_rev, and PT_rev's one save is this ticket's
    required = [r["name"] for r in plan["required_precedents"]]
    assert required == ["PT_rev"] and plan["conflict_candidates"] == []
    assert plan["required_precedents"][0]["reason"] == "required by PT_revc"
    assert set(plan) >= {"base", "required_precedents", "conditional_dependents", "review_items", "comparison", "final",
                         "required_but_not_packageable", "conflict_candidates", "graph", "max_objects", "capped"}
    ev = report.evidence["v2"]
    assert ev["required_precedents"] == required and "v2_error" not in report.evidence
    assert "v2 would add" in step(report).detail


async def test_the_comparison_lists_what_v2_adds_beyond_todays_expansion(env):
    report = await run(env)
    cmp = v2(report)["comparison"]
    assert [r["uuid"] for r in cmp["both"]] == [PT_REVC]
    assert [r["uuid"] for r in cmp["v2_only"]] == [PT_REV] and cmp["today_only"] == []
    assert cmp["v2_only"][0]["v2"] == "required by PT_revc"


async def test_the_graph_cross_checks_the_dependents_against_the_parsed_definition(env):
    report = await run(env)
    graph = v2(report)["graph"]
    # the scripted PT_revc body does not name cons!PT_rev, so the two sources disagree, and it is logged
    assert any(d["x"]["name"] == "PT_revc" and d["y"]["name"] == "PT_rev" and d["dependents_say"]
               and not d["parsed_definition_says"] for d in graph["disagreements"])
    asked = [c["object"] for c in graph["calls"]]
    assert len(asked) == len(set(asked))                                   # once each


async def test_picks_are_identical_with_the_flag_on_and_off(env):
    off = await run(env, flag=False)
    on = await run(env, flag=True)
    assert picks(on) == picks(off) and on.seeds == off.seeds and on.unresolved == off.unresolved
    assert step(off) is None and PT_REV not in {s.uuid for s in on.selected}       # v2's extra object is not applied


async def test_real_run_package_contents_are_identical_with_the_flag_on_and_off(env):
    await run(env, dry_run=False, flag=False)
    created_off = env.hub.args_for("addPackageObjects")[-1]["objects"]
    on = await run(env, dry_run=False, flag=True)
    assert env.hub.args_for("addPackageObjects")[-1]["objects"] == created_off
    assert on.state == "succeeded" and step(on).data["v2_plan"] is not None


async def test_dry_run_reads_the_graph_without_changing_or_writing_anything(env):
    report = await run(env)
    assert mutating_dev_calls(env.hub) == [] and not env.db.exists()
    assert env.hub.max_in_flight == 1 and any(t == "getObjectDependents" for t in env.hub.tools())
    assert step(report).data["ledger_writes"] == []


async def test_the_object_cap_fails_loudly_but_never_fails_the_run_or_changes_picks(env):
    clean = await run(env, flag=False, max_objects=1)
    report = await run(env, max_objects=1)
    data = step(report).data
    assert data["v2_plan"] is None                                         # the required PT_rev did not fit
    err = data["v2_plan_error"]
    assert err["code"] == "precedent_cap_exceeded" and err["max_objects"] == 1 and err["needed"] == 2
    assert [r["name"] for r in err["required"]] == ["PT_rev"]
    assert "refusing to drop a required object" in err["message"]
    assert step(report).status == "warning" and "V2 PLAN ERROR precedent_cap_exceeded" in step(report).detail
    assert report.evidence["v2_error"] == "precedent_cap_exceeded"
    assert report.state == "succeeded" and picks(report) == picks(clean)
    assert data["change_summaries"] is not None and data["intent"] is not None     # the rest of the evidence is intact


async def test_an_unreadable_dependents_answer_is_recorded_not_fatal(env):
    env.hub.responses["getObjectDependents"] = "Error: dependents are unavailable"
    clean = await run(env, flag=False)
    report = await run(env)
    plan = v2(report)
    assert plan is not None and plan["graph"]["dependents_lookup_failures"]
    assert report.state == "succeeded" and picks(report) == picks(clean)


async def test_a_failure_building_the_plan_keeps_the_rest_of_the_evidence(env, monkeypatch):
    async def boom(*args, **kwargs):
        raise RuntimeError("graph exploded")

    monkeypatch.setattr(a, "build_v2_plan", boom)
    report = await run(env)
    data = step(report).data
    assert data["v2_plan"] is None and data["v2_plan_error"]["code"] == "v2_plan_failed"
    assert data["change_summaries"] is not None and data["intent"] is not None and report.state == "succeeded"


async def test_a_guard_violation_while_planning_is_not_swallowed(env, monkeypatch):
    async def guard(*args, **kwargs):
        raise a.DryRunViolation("tried to write")

    monkeypatch.setattr(a, "build_v2_plan", guard)
    with pytest.raises(a.DryRunViolation):
        await run(env)


async def test_flag_off_builds_no_plan(env):
    report = await run(env, flag=False)
    assert step(report) is None and report.evidence is None
