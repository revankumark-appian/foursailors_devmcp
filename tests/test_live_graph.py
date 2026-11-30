"""Live, read-only check of the reference graph against the real Dev MCP (Project Tracker).

Opt-in: set DEVMCP_CONTRACT_CHECK=1 (and add `-s` to see the printed output). It calls
only `get*` and `list*` tools, refuses everything else, and creates, changes, exports and
inspects nothing:

* the real dependents of Project (`getObjectDependents`)
* the references parsed from the FULL current definition of PT_interface1
* a whole v2 plan for a ticket that names PT_interface1, with the cross-check
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import appian_webhook_server as server
from evidence_support import EvidenceContext
from picker_diff import DefinitionFetcher, full_references, summarize_changes
from picker_evidence import EvidenceConfig, attribute_changes, discover_pending, parse_ts
from picker_graph import GraphRules, build_v2_plan, dependent_rows
from picker_ledger import Ledger

ROOT = Path(__file__).resolve().parent.parent
PROJECT = "bb89681e-bbb8-4ca2-bb16-0b621363761b"
PT_INTERFACE1 = "_a-0000f098-a220-8000-9ba8-011c48011c48_10690"
CUSTOMER = "6d27af6a-2c96-4142-8e88-b3ef0427a699"
APP = "_a-0000f098-a220-8000-9ba8-011c48011c48_8278"
READ_ONLY = ("get", "list")


@pytest.fixture
async def live(tmp_path):
    if os.getenv("DEVMCP_CONTRACT_CHECK") != "1":
        pytest.skip("opt-in: set DEVMCP_CONTRACT_CHECK=1 to read the live graph")
    from appian_mcp_client import McpHub, load_mcp_configs

    configs = load_mcp_configs(workspace_root=ROOT)
    name = "appian-devmcp"
    if name not in configs:
        pytest.skip(f"{name!r} is not defined in mcp.json")
    hub = McpHub({name: configs[name]})
    errors = await hub.start([name])
    if errors.get(name):
        await hub.stop()
        pytest.skip(f"could not connect to {name}: {errors[name]}")
    calls: list[str] = []

    async def call(tool: str, args: dict[str, Any]) -> Any:
        assert tool.startswith(READ_ONLY), f"the live graph test may only read, not call {tool}"
        calls.append(tool)
        return await hub.call(name, tool, args)

    try:
        inventory, issues = await server.load_app_inventory(call, APP)
        assert not issues
        yield call, inventory, calls, tmp_path
    finally:
        await hub.stop()


def show(title: str, value: Any) -> None:
    print(f"\n--- {title}")
    print(value if isinstance(value, str) else json.dumps(value, indent=2, default=str))


async def test_live_dependents_of_project(live):
    call, inventory, _, _ = live
    result = await EvidenceContext(call).call_dict("getObjectDependents", {"object": PROJECT})
    rows = dependent_rows(result)
    distinct: dict[str, dict[str, Any]] = {}
    for r in rows:
        distinct.setdefault(r["uuid"], {"name": r.get("name"), "type": r.get("type"), "rows": 0,
                                        "in_inventory": r["uuid"] in inventory})
        distinct[r["uuid"]]["rows"] += 1
    show(f"getObjectDependents(Project): {len(rows)} rows, {len(distinct)} distinct objects", list(distinct.values()))
    assert rows and any(v["name"] == "PT_ProjectList" for v in distinct.values())
    assert any(v["name"] == "PT_Dashboard" for v in distinct.values())


async def test_live_references_of_pt_interface1(live):
    call, inventory, _, tmp_path = live
    ctx = EvidenceContext(call)
    definition = await DefinitionFetcher(ctx, tmp_path / "defs").fetch("INTERFACE", PT_INTERFACE1, None)
    refs = full_references("INTERFACE", definition, inventory)
    show("full_references(PT_interface1, current definition)", {
        "expression_lines": len(definition.expression.splitlines()),
        "references": [{k: r.get(k) for k in ("kind", "name", "resolved_uuid", "resolved")} for r in refs["references"]],
        "uuids": [inventory[u]["name"] for u in refs["uuids"]],
        "unresolved": [u["name"] for u in refs["unresolved"]], "plugin_nodes": refs["plugin_nodes"]})
    assert CUSTOMER in refs["uuids"]                                  # it reads the Customer record type


PT_REVC = "_a-0000f098-a220-8000-9ba8-011c48011c48_10635"
PT_REV = "_a-0000f098-a220-8000-9ba8-011c48011c48_10671"


async def test_live_a_whole_v2_plan_for_a_ticket_that_names_pt_interface1(live):
    await _live_plan(live, baseline="2026-11-29T00:00:00Z", started="2026-11-29T17:30:00Z",
                     seeds={PT_INTERFACE1: "named in the ticket"}, label="ticket names PT_interface1")


async def test_live_a_plan_where_a_picked_rule_uses_a_pending_constant(live):
    # PT_revc really reads cons!PT_rev, and both were saved after this baseline: PT_rev is a required precedent
    plan = await _live_plan(live, baseline="2026-11-24T00:00:00Z", started="2026-11-24T11:00:00Z",
                            seeds={PT_REVC: "named in the ticket"}, label="ticket names PT_revc")
    assert [r["name"] for r in plan["required_precedents"]] == ["PT_rev"]
    assert plan["required_precedents"][0]["reason"] == "required by PT_revc"


async def _live_plan(live, *, baseline: str, started: str, seeds: dict[str, str], label: str) -> dict[str, Any]:
    call, inventory, calls, tmp_path = live
    print(f"\n\n================ LIVE v2 PLAN: {label} (baseline {baseline}, work started {started}) ================")
    ctx = EvidenceContext(call)
    ledger = Ledger(tmp_path / "none.db", readonly=True)
    cfg = EvidenceConfig(baseline_default=parse_ts(baseline))
    pending = await discover_pending(ctx, ledger, cfg, app_uuid=APP, app_name="Project Tracker", env="target",
                                     inventory=inventory)
    attribution = await attribute_changes(
        ctx, ledger, cfg, pending, ticket_id="LIVE-1", app_uuid=APP, jira_developers=[],
        work_started_at=parse_ts(started), ended_at=datetime.now(tz=timezone.utc))
    run = await summarize_changes(ctx, pending, attribution, inventory, tmpdir=tmp_path / f"run-{len(calls)}")
    plan = await build_v2_plan(
        ctx, run.fetcher, pending=pending, inventory=inventory,
        seeds=seeds, eligible={},
        classes={o.uuid: [v.klass for v in o.versions] for o in attribution.objects},
        summaries=run.by_uuid(), today={u: {"name": inventory[u]["name"], "origin": "seed"} for u in seeds},
        rules=GraphRules(
            package_types=frozenset(server.PACKAGE_OBJECT_TYPES), blocklist=frozenset(server.EXPANSION_TYPE_BLOCKLIST),
            normalize_type=server.normalize_object_type, raw_token=server.raw_type_token, max_objects=40,
            application_uuid=APP))
    d = plan.to_dict()
    show("pending objects", [f"{o.name} {[v.token for v in o.pending]}" for o in pending.objects])
    show("attribution", {o.name: {v.token: v.klass for v in o.versions} for o in attribution.objects})
    show("v2 plan: base", [r["name"] for r in d["base"]])
    show("v2 plan: required precedents", d["required_precedents"])
    show("v2 plan: conditional dependents", d["conditional_dependents"])
    show("v2 plan: review items", d["review_items"])
    show("v2 plan: required but not packageable", d["required_but_not_packageable"])
    show("v2 plan: conflict candidates", d["conflict_candidates"])
    show("graph: edges", d["graph"]["edges"])
    show("graph: disagreements", d["graph"]["disagreements"])
    show("graph: dependents calls", d["graph"]["calls"])
    show("comparison with today", d["comparison"])
    assert all(r["uuid"] in inventory for r in d["final"])
    asked = [c["object"] for c in d["graph"]["calls"] if not c["cached"]]
    assert len(asked) == len(set(asked))
    assert set(calls) <= {"listApplicationObjects", "listObjects", "listObjectVersions", "getObjectDependents",
                          "getInterface", "getExpressionRule", "getRecordType", "getProcessModel", "getConstant",
                          "getCustomDataType", "listApplications"}
    return d
