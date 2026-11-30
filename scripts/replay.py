"""Replay real stories through the v2 picker, as of the time the work ended. READ-ONLY.

    uv run python scripts/replay.py                                   # every stories/*.yaml (not example.yaml)
    uv run python scripts/replay.py --stories stories/APP-12.yaml
    uv run python scripts/replay.py --holdout APP-3 APP-9             # reported separately, never swept
    uv run python scripts/replay.py --sweep                           # TEXT_MATCH_THRESHOLD x STRONG table
    uv run python scripts/replay.py --cache replay-out/dependents.json

For each story it runs the real orchestrator as a v2 DRY RUN with the Dev MCP seen as of the story's
`work_end` (later versions are ignored), then compares the proposal with the objects of the story's
hand-built package. Writes replay-report.json and replay-report.md to --out (default replay-out/).

Only tools named get*, list* or validate* can reach the Dev MCP. The ledger is never opened for
writing and never created. No claim, package, export, inspection or deploy is made. See stories/README.md.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import picker_replay as rp  # noqa: E402


def _floats(text: str) -> list[float]:
    return [float(x) for x in text.split(",") if x.strip()]


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


async def main_async(args: argparse.Namespace) -> int:
    import appian_webhook_server as a
    from appian_mcp_client import McpHub, load_mcp_configs

    try:
        stories = rp.load_stories([Path(p) for p in args.stories], include_examples=args.include_example)
        if args.only:
            stories = [s for s in stories if s.ticket_id in set(args.only)]
        tuning_stories, holdout_stories = rp.split_holdout(stories, args.holdout or [])
    except rp.StoryError as exc:
        log(f"story problem: {exc}")
        return 2
    if not stories:
        log("no stories found (example.yaml is skipped; pass --include-example to use it)")
        return 2
    few = rp.few_stories_warning(len(stories))
    if few:
        log(f"WARNING: {few}")

    name = a.DEV_MCP
    configs = load_mcp_configs(workspace_root=ROOT)
    if name not in configs:
        log(f"{name!r} is not defined in mcp.json")
        return 2
    real = McpHub({name: configs[name]})
    errors = await real.start([name])
    if errors.get(name):
        await real.stop()
        log(f"could not connect to {name}: {errors[name]}")
        return 2

    cache_path = Path(args.cache) if args.cache else None
    shared = rp.load_replay_cache(cache_path) if cache_path else {}
    hubs: dict[str, rp.AsOfHub] = {}

    def hub_for(story: rp.Story) -> rp.AsOfHub:
        if story.ticket_id not in hubs:
            hub = rp.AsOfHub(real, story.work_end)
            hub.dependents = shared                       # one dependents cache for the whole replay
            hubs[story.ticket_id] = hub
        return hubs[story.ticket_id]

    ledger_dir = rp.temp_ledger_dir()
    try:
        sweep = None
        if args.sweep:
            grid = rp.sweep_grid(args.sweep_thresholds, args.sweep_strong)
            if len(tuning_stories) < rp.MIN_STORIES:
                log(f"WARNING: the tuning set has only {len(tuning_stories)} stories; a sweep on so few will overfit")
            sweep = await rp.run_sweep(tuning_stories, hub_for, ledger_dir, grid, progress=log)
        tuning = await rp.run_all(tuning_stories, hub_for, ledger_dir, text_threshold=args.threshold,
                                  strong_threshold=args.strong, progress=log)
        holdout = await rp.run_all(holdout_stories, hub_for, ledger_dir, text_threshold=args.threshold,
                                   strong_threshold=args.strong, progress=log)
        report = rp.build_report(tuning, holdout, settings=(args.threshold, args.strong), sweep=sweep,
                                 n_stories=len(stories))
        js, md = rp.write_reports(report, Path(args.out))
        if cache_path:
            rp.save_replay_cache(cache_path, shared)
        calls = sum(len(h.calls) for h in hubs.values())
        log(f"done: {len(stories)} stories, {calls} read-only calls. Wrote {js} and {md}")
        return 0 if all(r["status"] == "ok" for r in tuning + holdout) else 1
    finally:
        rp.cleanup(ledger_dir)
        await real.stop()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--stories", nargs="+", default=[str(ROOT / "stories")], help="story files or directories")
    parser.add_argument("--include-example", action="store_true", help="also run stories/example.yaml (fictional)")
    parser.add_argument("--only", nargs="+", help="run only these ticket ids")
    parser.add_argument("--holdout", nargs="+", help="ticket ids kept out of any sweep and reported separately")
    parser.add_argument("--threshold", type=float, help="TEXT_MATCH_THRESHOLD for this replay")
    parser.add_argument("--strong", type=float, help="TEXT_MATCH_STRONG_THRESHOLD for this replay")
    parser.add_argument("--sweep", action="store_true", help="print a table of results per threshold setting")
    parser.add_argument("--sweep-thresholds", type=_floats, default=[0.4, 0.5, 0.6])
    parser.add_argument("--sweep-strong", type=_floats, default=[0.6, 0.7, 0.8])
    parser.add_argument("--cache", help="optional JSON file for getObjectDependents answers (replays only, never the ledger)")
    parser.add_argument("--out", default=str(ROOT / "replay-out"), help="where the reports go")
    return asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    sys.exit(main())
