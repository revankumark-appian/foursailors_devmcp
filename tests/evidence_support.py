"""Fixtures for the change-evidence tests: a fake Appian with version histories.

`World` holds objects and their saved versions and answers the three read tools
the evidence code uses (`listObjects`, `listObjectVersions`, `getCustomDataType`)
in the shapes captured from the live Dev MCP (docs/object-picking/spike-findings.md):

* `listObjects` takes a date-only `lastModifiedFrom` (a full timestamp is
  rejected), is capped at 50 per page, sorted newest first, and reports
  `lastModifiedOn` as a UTC string with no zone marker.
* `listObjectVersions` is newest first; a process model draft has `version: ""`
  and `isDraft: true`, and does not move `lastModifiedOn`.
* A custom data type has `versionId` and `lastModifiedAt` and no history.

The same fake serves the orchestrator-level tests through `evidence_hub`, which
also keeps the Project Tracker responses from `picking_support` and records the
largest number of calls that were ever in flight at once (the evidence code must
keep that at 1).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from picker_evidence import EvidenceConfig, EvidenceContext, parse_ts
from picker_ledger import Ledger
from picking_support import (
    CUSTOMER, EMPLOYEE, PROJECT, PT_APP_UUID, PT_ARTIFACTS_FOLDER, PT_CREATE_PROJECT, PT_CREATE_TASK,
    PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, PT_REVAN_TEST, PT_REVC, PT_TESTTT, TASK,
    ScriptedHub, pt_hub, pt_inventory,
)

ENV = "target"
DEV = "dev.alice"
OTHER = "dev.bob"
ADMIN = "admin.user"


def dt(text: str) -> datetime:
    parsed = parse_ts(text)
    assert parsed is not None, text
    return parsed


def ver(token: str, by: str, at: str, *, draft: bool = False) -> dict[str, Any]:
    """One saved version. `at` is any timestamp `parse_ts` reads."""
    return {"token": token, "by": by, "at": at, "draft": draft}


def _fmt_lmo(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]


@dataclass
class FakeObject:
    uuid: str
    name: str
    type: str
    versions: list[dict[str, Any]]            # oldest first
    lmo: str | None = None                    # override lastModifiedOn
    lmb: str | None = None                    # override lastModifiedBy
    no_history: bool = False


@dataclass
class FakeCdt:
    type_reference: str
    version_id: str
    last_modified_at: str
    created_by: str = ADMIN


@dataclass
class World:
    objects: dict[str, FakeObject] = field(default_factory=dict)
    cdts: dict[str, FakeCdt] = field(default_factory=dict)
    list_twins: bool = False                  # add `?list` entries to listObjects
    scan_args: list[dict[str, Any]] = field(default_factory=list)

    def add(self, uuid: str, name: str, type_: str, versions: list[dict[str, Any]], **kw: Any) -> FakeObject:
        obj = FakeObject(uuid, name, type_, versions, **kw)
        self.objects[uuid] = obj
        return obj

    def save(self, uuid: str, token: str, by: str, at: str, *, draft: bool = False) -> None:
        """Append a newer version, as a developer saving in Designer would."""
        self.objects[uuid].versions.append(ver(token, by, at, draft=draft))

    # -- derived views ------------------------------------------------------ #
    def _published(self, obj: FakeObject) -> list[dict[str, Any]]:
        return [v for v in obj.versions if not v["draft"]]

    def last_modified(self, obj: FakeObject) -> tuple[str, str]:
        if obj.lmo is not None:
            return obj.lmo, obj.lmb or ADMIN
        newest = self._published(obj)[-1]
        return _fmt_lmo(dt(newest["at"])), obj.lmb or newest["by"]

    # -- the three tools ---------------------------------------------------- #
    def list_objects(self, args: dict[str, Any]) -> dict[str, Any]:
        self.scan_args.append(dict(args))
        frm = args.get("lastModifiedFrom")
        if frm is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(frm)):
            raise McpToolError(
                f"Invalid lastModifiedFrom: {frm!r}. Expected an ISO date (yyyy-MM-dd).",
                server=a.DEV_MCP, tool="listObjects",
            )
        by = args.get("lastModifiedBy")
        rows = []
        for obj in self.objects.values():
            lmo, lmb = self.last_modified(obj)
            if frm is not None and dt(lmo).date().isoformat() < frm:
                continue
            if by and lmb not in by:         # exact match: the live filter is case-sensitive
                continue
            row = {"uuid": obj.uuid, "name": obj.name, "type": obj.type, "description": "",
                   "lastModifiedBy": lmb, "lastModifiedOn": lmo}
            rows.append((dt(lmo), row))
            if self.list_twins and obj.type == "DATA_TYPE":
                rows.append((dt(lmo), {**row, "uuid": obj.uuid + "?list", "name": obj.name + "?list"}))
        rows.sort(key=lambda r: r[0], reverse=True)
        limit = min(int(args.get("limit", 25)), 50)
        offset = int(args.get("offset", 0))
        page = [r for _, r in rows[offset:offset + limit]]
        return {"items": page, "total": len(rows), "limit": limit, "offset": offset}

    def list_versions(self, args: dict[str, Any]) -> dict[str, Any]:
        obj = self.objects.get(args["uuid"])
        if obj is None or obj.no_history:
            raise McpToolError(
                f"No version history available for {args['uuid']}: object not found, type could not be "
                "determined, or the type does not support version history (e.g. groups, folders).",
                server=a.DEV_MCP, tool="listObjectVersions",
            )
        ordered = list(reversed(obj.versions))     # newest first
        rows = []
        for i, v in enumerate(ordered):
            rows.append({
                "version": "" if v["draft"] else v["token"],
                "isCurrent": i == 0, "isDraft": v["draft"],
                "name": obj.name, "description": "", "savedBy": v["by"], "savedOn": v["at"],
            })
        limit = int(args.get("limit", 50))
        offset = int(args.get("offset", 0))
        return {"uuid": obj.uuid, "type": obj.type, "versions": rows[offset:offset + limit],
                "total": len(rows), "limit": limit, "offset": offset}

    def get_cdt(self, args: dict[str, Any]) -> dict[str, Any]:
        cdt = self.cdts.get(args["typeReference"])
        if cdt is None:
            raise McpToolError("API error (HTTP 404): not found", server=a.DEV_MCP, tool="getCustomDataType")
        return {"typeReference": cdt.type_reference, "name": cdt.type_reference.split("}")[1],
                "createdBy": cdt.created_by, "createdAt": "2026-10-29T14:02:37.330000+00:00",
                "lastModifiedAt": cdt.last_modified_at, "versionId": cdt.version_id, "fields": []}

    def handlers(self) -> dict[str, Any]:
        return {
            "listObjects": self.list_objects,
            "listObjectVersions": self.list_versions,
            "getCustomDataType": self.get_cdt,
        }


class EvidenceHub(ScriptedHub):
    """A scripted hub that also records how many calls overlapped."""

    def __init__(self, responses: dict[str, Any] | None = None):
        super().__init__(responses)
        self.in_flight = 0
        self.max_in_flight = 0

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any:
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            return await super().call(server, tool, arguments, **kw)
        finally:
            self.in_flight -= 1


def evidence_hub(world: World, **overrides: Any) -> EvidenceHub:
    """Project Tracker responses plus the world's evidence tools."""
    responses = dict(pt_hub().responses)
    responses.update(world.handlers())
    responses.update(overrides)
    return EvidenceHub(responses)


def ctx_for(hub: ScriptedHub) -> EvidenceContext:
    async def call(tool: str, args: dict[str, Any]) -> Any:
        return await hub.call(a.DEV_MCP, tool, args)

    return EvidenceContext(call)


# --------------------------------------------------------------------------- #
# Project Tracker with histories (dates follow the live data; see the spikes)
# --------------------------------------------------------------------------- #
def pt_world() -> World:
    w = World()
    w.add(CUSTOMER, "Customer", "RECORD_TYPE", [
        ver("1", ADMIN, "2026-10-29T13:53:00.100000+00:00"),
        ver("2", ADMIN, "2026-10-29T13:53:30.200000+00:00"),
        ver("3", ADMIN, "2026-10-29T14:13:53.827000+00:00"),
    ])
    w.add(EMPLOYEE, "Employee", "RECORD_TYPE", [
        ver("1", ADMIN, "2026-10-29T13:54:00.100000+00:00"),
        ver("2", ADMIN, "2026-10-29T13:55:00.200000+00:00"),
        ver("3", ADMIN, "2026-10-29T14:13:56.854000+00:00"),
    ])
    w.add(PROJECT, "Project", "RECORD_TYPE", [
        ver("1", ADMIN, "2026-10-29T14:14:09.830000+00:00"),
        ver("2", ADMIN, "2026-10-29T14:14:11.273000+00:00"),
        ver("3", ADMIN, "2026-10-29T14:14:12.121000+00:00"),
        ver("4", ADMIN, "2026-10-29T14:14:13.476000+00:00"),
        ver("5", ADMIN, "2026-11-12T19:05:43.662000+00:00"),
        ver("6", ADMIN, "2026-11-18T11:49:04.483000+00:00"),
    ])
    w.add(TASK, "Task", "RECORD_TYPE", [
        ver("1", ADMIN, "2026-10-29T14:14:28.809000+00:00"),
        ver("2", ADMIN, "2026-10-29T14:14:29.670000+00:00"),
        ver("3", ADMIN, "2026-10-29T14:14:30.463000+00:00"),
        ver("4", ADMIN, "2026-10-29T14:14:31.334000+00:00"),
        ver("5", ADMIN, "2026-10-29T14:14:32.084000+00:00"),
        ver("6", ADMIN, "2026-11-12T13:29:14.905000+00:00"),
    ])
    w.add(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", [
        ver("1", ADMIN, "2026-10-29T14:21:31+00:00"),
        ver("2", ADMIN, "2026-11-12T19:56:47+00:00"),
    ])
    w.add(PT_PROJECTLIST, "PT_ProjectList", "INTERFACE", [ver("1", ADMIN, "2026-10-29T14:21:35+00:00")])
    w.add(PT_INTERFACE1, "PT_interface1", "INTERFACE", [
        ver("1", ADMIN, "2026-11-24T12:28:42+00:00"),
        ver("2", ADMIN, "2026-11-24T12:29:09+00:00"),
        ver("3", ADMIN, "2026-11-24T12:32:26+00:00"),
    ])
    w.add(PT_REVC, "PT_revc", "EXPRESSION_RULE", [
        ver("1", ADMIN, "2026-11-24T11:47:36+00:00"),
        ver("2", ADMIN, "2026-11-24T11:47:53+00:00"),
        ver("3", ADMIN, "2026-11-24T11:49:18+00:00"),
        ver("4", ADMIN, "2026-11-24T11:54:18+00:00"),
        ver("5", ADMIN, "2026-11-24T11:59:31+00:00"),
        ver("6", ADMIN, "2026-11-24T12:19:20+00:00"),
    ], lmo="2026-11-24 12:19:19.712")
    w.add(PT_REV, "PT_rev", "CONSTANT", [ver("1", ADMIN, "2026-11-24T11:55:07+00:00")], lmo="2026-11-24 11:55:07.204")
    w.add(PT_ARTIFACTS_FOLDER, "PT_ARTIFACTS_FOLDER", "CONSTANT", [ver("1", ADMIN, "2026-10-29T14:13:38+00:00")],
          lmo="2026-10-29 14:13:38.470")
    w.add(PT_CREATE_PROJECT, "PT Create Project", "PROCESS_MODEL", [
        ver("1.0", ADMIN, "2026-10-29T14:14:40.100000+00:00"),
        ver("2.0", ADMIN, "2026-10-29T14:14:42.452000+00:00"),
    ])
    w.add(PT_CREATE_TASK, "PT Create Task", "PROCESS_MODEL", [
        ver("1.0", ADMIN, "2026-10-29T14:14:41.100000+00:00"),
        ver("2.0", ADMIN, "2026-10-29T14:14:43.864000+00:00"),
    ])
    w.add(PT_REVAN_TEST, "PT_revan_test", "PROCESS_MODEL", [
        ver("1.0", ADMIN, "2026-11-23T13:05:00.100000+00:00"),
        ver("2.0", ADMIN, "2026-11-23T13:07:55.169000+00:00"),
    ])
    # Published 1.0 to 4.0, then an unpublished draft: the draft does not move lastModifiedOn.
    w.add(PT_TESTTT, "PT_testtt", "PROCESS_MODEL", [
        ver("1.0", ADMIN, "2026-11-24T11:38:47.920000+00:00"),
        ver("2.0", ADMIN, "2026-11-24T12:13:30.670000+00:00"),
        ver("3.0", ADMIN, "2026-11-24T12:16:15.560000+00:00"),
        ver("4.0", ADMIN, "2026-11-24T12:19:15.420000+00:00"),
        ver("", ADMIN, "2026-11-24T12:32:22.930000+00:00", draft=True),
    ], lmo="2026-11-24 12:19:15.416")
    # Present in the listing, not packageable: never in the inventory.
    w.add("_e-0000f098-a1da-8000-9af5-01075c01075c_73", "PT Users", "GROUP",
          [ver("1", ADMIN, "2026-10-29T14:13:36+00:00")], lmo="2026-10-29 14:13:36.326", no_history=True)
    return w


def ledger_in(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "state" / "picker.db")


def config(**kw: Any) -> EvidenceConfig:
    """An EvidenceConfig for tests: Alice is mapped, a 15 minute buffer."""
    base: dict[str, Any] = dict(
        user_map={"alice@jira": DEV, "bob@jira": OTHER},
        jira_id_format="account_id",
        window_buffer_minutes=15,
    )
    base.update(kw)
    return EvidenceConfig(**base)


def inventory() -> dict[str, dict[str, Any]]:
    return pt_inventory()


APP = PT_APP_UUID
