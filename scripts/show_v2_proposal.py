"""Run a PICKER_MODE=v2 DRY RUN against the live Dev MCP and print the proposal. Read-only.

    uv run python scripts/show_v2_proposal.py                       # three built-in cases on Project Tracker
    uv run python scripts/show_v2_proposal.py --ticket "Fixed PT_revc" --baseline 2026-11-24T00:00:00Z \
        --work-started 2026-11-24T11:00:00Z [--seed PT_revc ...]

It drives the real orchestrator (`PackagingWorkflow.run(dry_run=True)`) with the mode forced to v2, so
what it prints is what the webhook would answer for `?dry_run=true`. Only tools named get*, list* or
validate* can reach the Dev MCP (the orchestrator's own dry-run guard, plus a second check here), the
ledger is a temp path that is never created, and no package, export or inspection is made.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import appian_webhook_server as a  # noqa: E402
from picker_evidence import EvidenceConfig, parse_ts  # noqa: E402

ALLOWED = ("get", "list", "validate")
CASES = [
    {"label": "label change on PT_interface1 (the ticket names no object)",
     "ticket": "The text field label on the interface was changed to PT interface 1",
     "baseline": "2026-11-29T00:00:00Z", "started": "2026-11-29T17:30:00Z", "seeds": []},
    {"label": "a ticket whose text names PT_revc",
     "ticket": "Fixed a bug in the PT_revc rule",
     "baseline": "2026-11-24T00:00:00Z", "started": "2026-11-24T11:00:00Z", "seeds": []},
    {"label": "the same, with PT_revc listed as an explicit seed",
     "ticket": "Rule change",
     "baseline": "2026-11-24T00:00:00Z", "started": "2026-11-24T11:00:00Z", "seeds": ["PT_revc"]},
]


class ReadOnlyHub:
    """Delegates to the real hub but refuses any tool that is not a read."""

    def __init__(self, hub: Any):
        self.hub = hub
        self.calls: list[str] = []

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any:
        if not tool.startswith(ALLOWED):
            raise RuntimeError(f"refused: {tool} is not a read tool")
        self.calls.append(tool)
        return await self.hub.call(server, tool, arguments or {}, **kw)


def short(value: Any, limit: int = 110) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= limit else text[:limit] + "..."


def print_entry(e: dict[str, Any]) -> None:
    print(f"  - {e['name'] or e['uuid']} [{e['type']}]  confidence={e['confidence']}  origin={e['origin']}")
    print(f"      reason: {e['reason']}")
    for extra in e["reasons"][1:]:
        print(f"      also:   {extra}")
    print("      signals: " + "; ".join(f"{s['source']}={short(s['value'], 70)} (w {s['weight']})" for s in e["signals"]))
    if e.get("change_summary"):
        cs = e["change_summary"]
        print(f"      change [{cs['scope']}] {cs['version_range']}: {short(cs['summary_text'])}")
    if e.get("required_by"):
        print(f"      required by: {', '.join(e['required_by'])}")
    if e.get("conflicts"):
        print(f"      conflicts: {', '.join(e['conflicts'])}")
    for w in e.get("warnings", []):
        print(f"      WARNING: {w}")


def print_proposal(report: Any) -> None:
    p = report.proposal
    print(f"run state: {report.state}   mode: {p['attribution_mode']} ({p['attribution_mode_reason']})")
    print(f"counts: {p['counts']}")
    for tier in ("auto", "review", "excluded"):
        print(f"\n{tier.upper()} ({len(p[tier])})")
        for e in p[tier]:
            print_entry(e)
        if not p[tier]:
            print("  (none)")
    print(f"\nCONFLICTS ({len(p['conflicts'])})")
    for c in p["conflicts"]:
        o = c["object"]
        print(f"  - {o['name']} [{c['severity']}] {c['kind']}: {c['reason']}")
        for v in c["versions"]:
            print(f"      v{v['token']} saved {v['saved_on']} by {v['saved_by']} -> {v['belongs_to']} ({v['class']})")
        if c.get("claimed_by"):
            print(f"      claimed by: {c['claimed_by']}")
        if c.get("foreign_change"):
            print(f"      their change: {short(c['foreign_change']['summary_text'])}")
    if not p["conflicts"]:
        print("  (none)")
    if p["warnings"]:
        print(f"\nWARNINGS: {p['warnings']}")
    print(f"\nselected (the picks in v2 mode): {[s.name for s in report.selected]}")
    print(f"seeds derived from the signals: {report.seeds}")


async def run_case(hub: ReadOnlyHub, case: dict[str, Any], tmp: Path) -> int:
    a.PICKER_MODE = "v2"
    a.PICKER_V2_EVIDENCE = False
    a.EVIDENCE_CONFIG = EvidenceConfig(baseline_default=parse_ts(case["baseline"]))
    a.PICKER_DB_PATH = str(tmp / "never-created" / "picker.db")
    a._ledgers = {}
    a.PICKER_TMP_DIR = None
    meta: dict[str, Any] = {"target_env": "target", "application_name": "Project Tracker",
                            "comments": [case["ticket"]], "work_started_at": case["started"]}
    if case["seeds"]:
        meta["appian_objects_to_package"] = case["seeds"]
    payload = a.JiraWebhookPayload.model_validate({"ticket_id": "LIVE-1", "status": "Ready for Test", "metadata": meta})
    report = a.RunReport(run_id="live", ticket_id="LIVE-1", jira_status="Ready for Test", target_env="target")
    print(f"\n{'=' * 100}\nCASE: {case['label']}\n  ticket: {case['ticket']!r}   seeds: {case['seeds']}\n"
          f"  baseline {case['baseline']}, work started {case['started']}\n{'=' * 100}")
    try:
        await a.PackagingWorkflow(hub).run(payload, report, dry_run=True)
    except Exception as exc:  # noqa: BLE001 - report it
        print(f"RUN FAILED: {type(exc).__name__}: {exc}   (error_code={report.error_code})")
        return 1
    print_proposal(report)
    return 0


async def main_async(cases: list[dict[str, Any]]) -> int:
    from appian_mcp_client import McpHub, load_mcp_configs

    name = a.DEV_MCP
    configs = load_mcp_configs(workspace_root=ROOT)
    if name not in configs:
        print(f"{name!r} is not defined in mcp.json")
        return 2
    real = McpHub({name: configs[name]})
    errors = await real.start([name])
    if errors.get(name):
        await real.stop()
        print(f"could not connect to {name}: {errors[name]}")
        return 2
    hub = ReadOnlyHub(real)
    tmp = Path(tempfile.mkdtemp(prefix="show-v2-"))
    try:
        rc = 0
        for case in cases:
            rc |= await run_case(hub, case, tmp)
        print(f"\nread-only calls made: {len(hub.calls)} ({sorted(set(hub.calls))})")
        return rc
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        await real.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--ticket", help="ticket text (runs one case instead of the built-in three)")
    parser.add_argument("--seed", action="append", default=[], help="an explicit object name; repeat for several")
    parser.add_argument("--baseline", default="2026-11-24T00:00:00Z")
    parser.add_argument("--work-started", default="2026-11-24T11:00:00Z")
    args = parser.parse_args()
    cases = CASES if not args.ticket else [{
        "label": "custom", "ticket": args.ticket, "baseline": args.baseline, "started": args.work_started,
        "seeds": args.seed}]
    return asyncio.run(main_async(cases))


if __name__ == "__main__":
    sys.exit(main())
