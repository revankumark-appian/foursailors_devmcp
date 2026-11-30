"""Print ChangeSummary and matcher output for real objects. Read-only.

    uv run python scripts/show_change_summaries.py
    uv run python scripts/show_change_summaries.py --baseline 2026-11-24T00:00:00Z \
        --ticket "Some ticket text" --ticket "Another one"

Part a: the diff of each pending version step, then the combined summary against
`previous_token`, for PT_interface1, Project (v5 vs v6) and PT_testtt.
Part b: the intent matcher for each --ticket text against the live pending set.

Read-only: only tools whose names start with `get` or `list` are allowed, and
anything else is refused before it reaches the MCP. Nothing is created, changed,
exported or inspected, and the ledger is opened read-only (it need not exist).
Expression files go to a temp dir that is removed at the end.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import appian_webhook_server as server  # noqa: E402
from picker_diff import DefinitionFetcher, summarize_changes, summarize_versions  # noqa: E402
from picker_evidence import (  # noqa: E402
    EvidenceConfig, EvidenceContext, attribute_changes, discover_pending, parse_ts,
)
from picker_intent import IntentConfig, match_intent  # noqa: E402
from picker_ledger import Ledger  # noqa: E402

DEFAULT_TICKETS = [
    "The screen now shows the label PT interface 1 on the text field.",
    "Customers can now be assigned a region",
    "Update the Project record type",
    "The v3 heading now shows on the screen",
    "The text field label on the interface was changed to PT interface 1",
]
READ_ONLY_PREFIXES = ("get", "list")


class RefusedTool(RuntimeError):
    pass


def show(title: str, value: Any = None) -> None:
    print(title if value is None else f"{title}: {value}")


def _short(items: list[Any], limit: int = 8) -> list[Any]:
    return items[:limit] + ([f"... +{len(items) - limit} more"] if len(items) > limit else [])


def print_summary(label: str, s: Any) -> None:
    d = s.to_dict()
    print(f"\n--- {label}")
    print(f"  {d['name']} ({d['type']})  version_range={d['version_range']}  status={d['status']}")
    print(f"  is_new={d['is_new']}  is_breaking={d['is_breaking']}")
    print(f"  summary_text: {d['summary_text']}")
    print(f"  scope: {d['scope']}")
    print(f"  added_terms: {_short(d['added_terms'])}")
    print(f"  removed_terms: {_short(d['removed_terms'])}")
    print(f"  added_literals: {_short(d['added_literals'])}   removed_literals: {_short(d['removed_literals'])}")
    print(f"  context_terms: {_short(d['context_terms'])}")
    refs = [f"{r['kind']}:{r['name']}" + (" (resolved)" if r.get("resolved") else "") for r in d["referenced_identifiers"]]
    print(f"  referenced_identifiers: {_short(refs)}")
    if d["breaking_reasons"]:
        print(f"  breaking_reasons: {d['breaking_reasons']}")
    if d["review_reasons"]:
        print(f"  review_reasons: {d['review_reasons']}")
    keep = {k: v for k, v in d["details"].items() if k not in ("vocabulary", "preview", "empty_body")}
    if keep:
        text = json.dumps(keep, default=str)
        print(f"  details: {text if len(text) < 700 else text[:700] + ' ...'}")


async def run(args: argparse.Namespace) -> int:
    from appian_mcp_client import McpHub, load_mcp_configs

    name = "appian-devmcp"
    configs = load_mcp_configs(workspace_root=ROOT)
    if name not in configs:
        print(f"{name!r} is not defined in mcp.json")
        return 2
    hub = McpHub({name: configs[name]})
    errors = await hub.start([name])
    if errors.get(name):
        await hub.stop()
        print(f"could not connect to {name}: {errors[name]}")
        return 2

    calls: list[str] = []

    async def call(tool: str, call_args: dict[str, Any]) -> Any:
        if not tool.startswith(READ_ONLY_PREFIXES):
            raise RefusedTool(f"refused: {tool} is not a get/list tool")
        calls.append(tool)
        return await hub.call(name, tool, call_args)

    tmp = Path(tempfile.mkdtemp(prefix="show-summaries-"))
    try:
        baseline = parse_ts(args.baseline)
        cfg = EvidenceConfig(baseline_default=baseline)
        ledger = Ledger(tmp / "none.db", readonly=True)
        apps = await call("listApplications", {})
        rows = apps.get("items") or apps.get("applications") or [] if isinstance(apps, dict) else []
        app = next((r for r in rows if str(r.get("name", "")).lower() == args.app.lower()), None)
        if app is None:
            print(f"application {args.app!r} not found")
            return 2
        app_uuid = app["uuid"]
        descriptions: dict[str, str] = {}
        inventory, issues = await server.load_app_inventory(call, app_uuid, descriptions)
        show("application", f"{args.app} ({len(inventory)} packageable objects, {len(issues)} inventory issues)")
        ctx = EvidenceContext(call)
        pending = await discover_pending(
            ctx, ledger, cfg, app_uuid=app_uuid, app_name=args.app, env=args.env, inventory=inventory)
        show("baseline", f"{pending.baseline.isoformat() if pending.baseline else None} ({pending.baseline_source})")
        show("pending objects", [f"{o.name} [{o.type}] tokens={[v.token or 'draft' for v in o.pending]} "
                                 f"previous={o.previous_token}" for o in pending.objects])

        by_name = {str(m.get("name")): u for u, m in inventory.items() if m.get("name")}
        fetcher = DefinitionFetcher(ctx, tmp / "expr")

        async def diff(obj_type: str, uuid: str, obj_name: str, old: str | None, new: str | None) -> Any:
            return await summarize_versions(
                fetcher, obj_type=obj_type, uuid=uuid, name=obj_name, old_token=old, new_token=new, inventory=inventory)

        print("\n================ PART A: ChangeSummary ================")
        uuid = by_name.get("PT_interface1")
        obj = pending.by_uuid().get(uuid) if uuid else None
        if obj is None:
            print("\nPT_interface1: not pending at this baseline (use --baseline to include it)")
        else:
            tokens = [v.token for v in reversed(obj.pending) if v.token]          # oldest first
            print(f"\n##### PT_interface1: pending versions {tokens}, previous_token={obj.previous_token}")
            chain = [obj.previous_token] + tokens
            for old, new in zip(chain, chain[1:]):
                print_summary(f"step {old or '(none)'} -> {new}",
                              await diff("INTERFACE", uuid, "PT_interface1", old, new))
            print_summary(
                f"COMBINED {obj.previous_token or '(none)'} -> {obj.ledger_token}",
                await diff("INTERFACE", uuid, "PT_interface1", obj.previous_token, obj.ledger_token))

        pm = by_name.get("PT_testtt")
        if pm:
            listing = await ctx.call_dict("listObjectVersions", {"uuid": pm, "limit": 50})
            rows = listing.get("versions") or []
            published = [str(r["version"]) for r in rows if not r.get("isDraft") and r.get("version")]
            has_draft = any(r.get("isDraft") for r in rows)
            newest = published[0] if published else None
            print(f"\n##### PT_testtt: published versions (newest first) {published}; unpublished draft: {has_draft}")
            if newest and args.pm_from in published:
                print_summary(f"{args.pm_from} -> {newest} (newest non-draft)",
                              await diff("PROCESS_MODEL", pm, "PT_testtt", args.pm_from, newest))
            if newest and has_draft:
                print_summary(f"informational only: {newest} -> current draft (never ships)",
                              await diff("PROCESS_MODEL", pm, "PT_testtt", newest, None))

        project = by_name.get("Project")
        if project:
            print("\n##### Project v5 vs v6")
            print_summary("5 -> 6", await diff("RECORD_TYPE", project, "Project", "5", "6"))

        print("\n================ PART B: matcher ================")
        # Attribution: a work window starting at --work-started, no ledger, identity not used (window_only).
        attribution = await attribute_changes(
            ctx, ledger, cfg, pending, ticket_id="SHOW-1", app_uuid=app_uuid, jira_developers=[],
            work_started_at=parse_ts(args.work_started), ended_at=datetime.now(tz=timezone.utc))
        show("attribution", f"{attribution.mode} ({attribution.mode_reason}); work window starts {args.work_started}")
        for ao in attribution.objects:
            show(f"  {ao.name}", {v.token: v.klass for v in ao.versions})
        run_summaries = await summarize_changes(ctx, pending, attribution, inventory, tmpdir=tmp / "run")
        by_uuid = run_summaries.by_uuid()
        foreign = run_summaries.foreign_by_uuid()
        show("summaries built for pending objects (primary)",
             [f"{s.name} [{s.scope}] {s.version_range}: {s.summary_text}" for s in run_summaries.summaries])
        show("foreign summaries", [f"{s.name} {s.version_range}: {s.summary_text}" for s in run_summaries.foreign])
        show("basis", run_summaries.basis)
        tickets = args.ticket or DEFAULT_TICKETS
        icfg = IntentConfig.from_env()
        for text in tickets:
            result = match_intent(text, pending.objects, inventory, summaries=by_uuid, foreign_summaries=foreign,
                                  descriptions=descriptions, config=icfg)
            print(f"\n##### Ticket: {text!r}")
            print(f"  ticket_terms: {result.ticket_terms}")
            print(f"  thresholds: match >= {result.text_threshold}, strong >= {result.strong_threshold} "
                  f"(and a changed-term match); synonyms: {result.synonyms_source}")
            for c in result.candidates:
                # The matcher has no `confidence` field (labels come with the Phase 5 tiers); this is
                # the same decision shown in words.
                confidence = "strong" if c.strong else ("match" if c.matched else "none")
                print(f"  - {c.name} [{c.type}] pending={c.pending} text_score={c.text_score} "
                      f"confidence={confidence} eligible={c.eligible} named_in_ticket={c.named_in_ticket} "
                      f"name_coverage={c.name_coverage} evidence_basis={c.evidence_basis}")
                print(f"      eligible_reason: {c.eligible_reason}")
                print(f"      matched_terms: {c.matched_terms}")
                for e in c.evidence_strings:
                    print(f"      evidence: {e}")
        print(f"\nread-only calls made: {len(calls)} ({sorted(set(calls))})")
        return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        await hub.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--app", default="Project Tracker")
    parser.add_argument("--env", default="target")
    parser.add_argument("--baseline", default="2026-11-29T00:00:00Z",
                        help="treat everything saved after this as pending (ISO time)")
    parser.add_argument("--pm-from", default="4.0", help="PT_testtt version to diff against its newest published one")
    parser.add_argument("--work-started", default="2026-11-29T17:30:00Z",
                        help="start of the ticket's work window (ISO time): saves after it are 'mine'")
    parser.add_argument("--ticket", action="append", help="ticket text to match; repeat for several")
    return asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
