"""Scripted environments for Phase 5b: real v2 runs, the review gate and claims. Stubs only: nothing is live.

`clean_env` has one pending object, this ticket's, so a v2 run goes straight through. `busy_env` is the full
Project Tracker history, where the proposal has review items and conflicts, so it stops for review.
Packages are scripted: `createPackage` records the name (and refuses a name that is taken, as Appian does),
`listPackages` lists them, `addPackageObjects` succeeds unless told otherwise.
"""

from __future__ import annotations

import sqlite3
from typing import Any

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from diff_fixtures import constant_body, diff_hub, diff_world, DiffWorld
from evidence_support import APP, DEV, ENV, config, dt, ver
from picker_ledger import Ledger
from picking_support import PT_REV, make_payload, make_report

T1 = dt("2026-11-24T12:00:00Z")
BASELINE = dt("2026-11-20T00:00:00Z")


def clean_world() -> DiffWorld:
    """PT_rev only, saved once by this ticket's developer inside the work window."""
    w = DiffWorld()
    w.add(PT_REV, "PT_rev", "CONSTANT", [ver("1", DEV, "2026-11-24T11:55:07+00:00")], lmo="2026-11-24 11:55:07.204")
    w.define(PT_REV, "1", constant_body("one"))
    return w


class RealEnv:
    def __init__(self, monkeypatch: Any, tmp_path: Any, world: DiffWorld, *, mode: str | None = "v2"):
        self.world, self.mp = world, monkeypatch
        self.db = tmp_path / "state" / "picker.db"
        self.packages: list[str] = []                 # names that exist in the application
        self.created: list[dict[str, Any]] = []       # createPackage calls that succeeded
        self.add_response: Any = {"success": True}
        self.hooks: dict[str, Any] = {}               # tool -> callable run before the answer (to simulate a race)
        self.hub = diff_hub(
            world, listPackages=self._list_packages, createPackage=self._create_package,
            addPackageObjects=self._add_objects)
        monkeypatch.setattr(a.hub, "call", self.hub.call)
        monkeypatch.setattr(a, "PICKER_DB_PATH", str(self.db))
        monkeypatch.setattr(a, "_ledgers", {})
        monkeypatch.setattr(a, "_app_locks", {})
        monkeypatch.setattr(a, "EVIDENCE_CONFIG", config(baseline_default=BASELINE))
        monkeypatch.setattr(a, "PICKER_MODE", mode)
        monkeypatch.setattr(a, "PICKER_V2_EVIDENCE", False)
        monkeypatch.setattr(a, "PICKER_TMP_DIR", str(tmp_path))
        monkeypatch.setattr(a, "_utcnow", lambda: T1)
        monkeypatch.setattr(a, "store", a.RunStore())

    def _list_packages(self, args: dict[str, Any]) -> dict[str, Any]:
        return {"items": [{"uuid": f"old-{i}", "name": n} for i, n in enumerate(self.packages)], "total": len(self.packages)}

    def _create_package(self, args: dict[str, Any]) -> dict[str, Any]:
        if "createPackage" in self.hooks:
            self.hooks["createPackage"](args)
        if args["name"].casefold() in {n.casefold() for n in self.packages}:
            raise McpToolError(f"A package named {args['name']!r} already exists", server=a.DEV_MCP, tool="createPackage")
        self.packages.append(args["name"])
        self.created.append(args)
        return {"uuid": f"pkg-{len(self.created)}", "name": args["name"]}

    def _add_objects(self, args: dict[str, Any]) -> Any:
        if "addPackageObjects" in self.hooks:
            self.hooks["addPackageObjects"](args)
        return self.add_response

    # -- helpers ------------------------------------------------------------- #
    def ledger(self) -> Ledger:
        return Ledger(self.db)

    def claims(self, ticket: str | None = None, states: tuple[str, ...] = ("claimed", "shipped", "released")) -> list[Any]:
        if not self.db.exists():
            return []
        out: list[Any] = []
        with sqlite3.connect(self.db) as conn:
            conn.row_factory = sqlite3.Row
            for r in conn.execute("SELECT * FROM claims ORDER BY id"):
                if r["state"] in states and (ticket is None or r["ticket_id"] == ticket):
                    out.append(dict(r))
        return out

    def claim_other(self, ticket: str, uuid: str, token: str | None, *, name: str = "x", type_: str = "CONSTANT") -> None:
        """Another ticket's claim, written straight into the table (as 5b's own writer would)."""
        Ledger(self.db).write_claims(
            APP, ticket, "run-other", [{"object_uuid": uuid, "token": token, "name": name, "type": type_}],
            claimed_at=dt("2026-11-24T11:00:00Z"))

    async def run(self, *, ticket: str = "APP-4242", objects: tuple[str, ...] = ("PT_rev",), dry_run: bool = False,
                  mode: str | None = "v2", **meta: Any) -> Any:
        self.mp.setattr(a, "PICKER_MODE", mode)
        report = make_report(ticket_id=ticket, run_id=f"run-{ticket}")
        payload = make_payload(["Changed the constant."], objects=list(objects) or None, ticket_id=ticket, **meta)
        payload.timestamp = T1
        await a.store.create(report)
        await a.PackagingWorkflow(self.hub).run(payload, report, dry_run=dry_run)
        return report


def step(report: Any, name: str) -> Any:
    return next((s for s in report.steps if s.name == name), None)


def busy_world() -> DiffWorld:
    return diff_world()
