"""Reads and checks around a deploy (object picking v2.1, Phase 5b): drift and shipped records.

An export captures an object as it is when the export starts, so a save made after
packaging ships too. Two reads of the newest NON-draft version token of every object in the
package bracket the export:

* before it (`drift_check`): a version newer than the one this ticket claimed is a drift.
  The deploy stops (`needs_attention`) unless that object is named in `accept_drift`.
* after it: if the token is unchanged, the pre-export read is what the export held, and it is
  what gets recorded as shipped. If it changed, the export may hold either, so no shipped row
  is written for that object. It stays pending, which is the safe side.

Everything here is read-only against Appian. Nothing is invented: the object list is the
package's own, as `getPackage` reports it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping

from appian_mcp_client import McpError, McpTimeoutError, McpToolError, McpUnavailableError
from picker_evidence import EvidenceContext, _version, iso, parse_ts, token_key

log = logging.getLogger("appian.deploy-reads")

CDT_TYPE = "DATA_TYPE"
RECENT_VERSIONS = 10


@dataclass
class TokenRead:
    uuid: str
    name: str | None
    type: str | None
    token: str | None = None
    saved_by: str | None = None
    saved_on: datetime | None = None
    source: str = "versions"                  # versions | cdt | none (the type keeps no history)
    error: str | None = None
    recent: list[dict[str, Any]] = field(default_factory=list)      # newest non-draft versions, newest first

    def to_dict(self) -> dict[str, Any]:
        return {"uuid": self.uuid, "name": self.name, "type": self.type, "token": self.token,
                "saved_by": self.saved_by, "saved_on": iso(self.saved_on), "source": self.source, "error": self.error}


async def package_objects(
    call: Callable[..., Any], package_uuid: str, normalize_type: Callable[[str | None], str | None],
) -> list[dict[str, Any]]:
    """The objects in a package, from `getPackage` on the source: `{uuid, name, type}`."""
    result = await call("getPackage", {"uuid": package_uuid})
    if not isinstance(result, dict):
        raise McpToolError(f"getPackage returned {type(result).__name__} instead of a package: {str(result)[:200]}",
                           server="appian-devmcp", tool="getPackage")
    out: list[dict[str, Any]] = []
    for row in result.get("objects") or []:
        if not isinstance(row, dict) or not row.get("uuid"):
            continue
        name = row.get("name")
        if isinstance(name, dict):
            name = next((v for v in name.values() if isinstance(v, str)), None)
        out.append({"uuid": str(row["uuid"]), "name": name, "type": normalize_type(row.get("type")) or row.get("type")})
    return out


async def read_tokens(ctx: EvidenceContext, objects: list[dict[str, Any]]) -> dict[str, TokenRead]:
    """The newest non-draft version of each object, one object at a time.

    A read that fails is kept on the result (`error`), never raised, so the caller decides
    whether an unreadable object blocks. An object whose type keeps no history reads as
    `source="none"` with no token and no error.
    """
    out: dict[str, TokenRead] = {}
    for obj in objects:
        uuid, name, type_ = obj["uuid"], obj.get("name"), obj.get("type")
        read = TokenRead(uuid=uuid, name=name, type=type_)
        try:
            if type_ == CDT_TYPE:
                data = await ctx.call_dict("getCustomDataType", {"typeReference": uuid})
                read.source = "cdt"
                read.token = str(data["versionId"]) if data.get("versionId") is not None else None
                read.saved_on = parse_ts(data.get("lastModifiedAt"))
                read.saved_by = None                       # custom data types do not record who saved them
                read.recent = [{"token": read.token, "saved_by": None, "saved_on": iso(read.saved_on)}]
            else:
                data = await ctx.call_dict("listObjectVersions", {"uuid": uuid, "limit": RECENT_VERSIONS})
                versions = [_version(r) for r in data.get("versions") or [] if isinstance(r, dict)]
                published = [v for v in versions if not v.is_draft and v.token]
                if published:
                    newest = published[0]
                    read.token, read.saved_by, read.saved_on = newest.token, newest.saved_by, newest.saved_on
                read.recent = [{"token": v.token, "saved_by": v.saved_by, "saved_on": iso(v.saved_on)} for v in published]
        except (McpUnavailableError, McpTimeoutError):
            raise
        except (McpToolError, McpError) as exc:
            if "No version history" in str(exc):
                read.source = "none"
            else:
                read.error = str(exc)[:300]
        out[uuid] = read
    return out


def _newer(token: str | None, than: str | None) -> bool:
    a, b = token_key(token), token_key(than)
    if a is not None and b is not None:
        return a > b
    return token is not None and than is not None and token != than       # not comparable: any difference counts


def find_drift(
    claimed: Mapping[str, list[str | None]], now: Mapping[str, TokenRead],
) -> list[dict[str, Any]]:
    """Objects whose newest version is newer than what the ticket claimed, or that cannot be read."""
    drift: list[dict[str, Any]] = []
    for uuid, tokens in claimed.items():
        read = now.get(uuid)
        if read is None:
            continue                                            # not in the package any more: nothing to ship
        real = [t for t in tokens if t is not None]
        if read.error:
            drift.append({"uuid": uuid, "name": read.name, "type": read.type, "claimed": real, "current": None,
                          "new_versions": [], "unreadable": True,
                          "reason": f"its current version could not be read ({read.error})"})
            continue
        if not real or read.token is None:
            continue
        top = max(real, key=lambda t: token_key(t) or ())
        if _newer(read.token, top):
            fresh = [v for v in read.recent if _newer(v["token"], top)] or [
                {"token": read.token, "saved_by": read.saved_by, "saved_on": iso(read.saved_on)}]
            who = sorted({v["saved_by"] for v in fresh if v.get("saved_by")})
            drift.append({
                "uuid": uuid, "name": read.name, "type": read.type, "claimed": real, "current": read.token,
                "new_versions": fresh, "unreadable": False,
                "reason": f"saved after packaging: v{', v'.join(str(v['token']) for v in fresh)} "
                          f"by {', '.join(who) or 'an unknown author'} (newest {iso(read.saved_on)})"})
    return drift


def verified_rows(
    pre: Mapping[str, TokenRead], post: Mapping[str, TokenRead],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`(rows to record as shipped, objects left pending)`.

    A row is written only when the pre-export and post-export tokens are identical and both reads
    worked. The token recorded is the pre-export one.
    """
    rows: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for uuid, before in pre.items():
        after = post.get(uuid)
        if before.error or after is None or after.error:
            skipped.append({"uuid": uuid, "name": before.name, "reason": "it could not be read before and after the export",
                            "before": before.token, "after": after.token if after else None})
        elif before.token != after.token:
            skipped.append({"uuid": uuid, "name": before.name, "reason": "its version changed during the export, so what "
                            "shipped is unknown; it stays pending", "before": before.token, "after": after.token})
        else:
            rows.append({"object_uuid": uuid, "token": before.token, "saved_on": before.saved_on,
                         "name": before.name, "type": before.type})
    for uuid, after in post.items():
        if uuid not in pre:
            skipped.append({"uuid": uuid, "name": after.name, "reason": "it joined the package after the pre-export read "
                            "(an auto-fix), so it is not verified", "before": None, "after": after.token})
    return rows, skipped
