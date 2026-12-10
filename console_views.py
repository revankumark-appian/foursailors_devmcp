"""Slim run views for the Appian Release Console (GET /console/runs and /console/runs/{id}).

A full run report is 50 to 200 KB: every proposal entry carries its signals and evidence, and steps carry
their raw data. Appian stores and parses far less comfortably (a MariaDB `text` column is 64 KB), so the
console gets these views instead: fixed keys, short strings, no signals or evidence blobs, and a detail that
is trimmed until it fits `DETAIL_BUDGET_BYTES`.

Pure functions over `RunReport.model_dump()` dicts, so they are cheap to test and never touch Appian.
"""

from __future__ import annotations

import json
from typing import Any, Iterable, Mapping

DETAIL_BUDGET_BYTES = 28_000          # requirement 4.3: every console read under 30 KB
STEP_DETAIL_CHARS = 300
TEXT_CHARS = 200
MAX_REASONS = 3
MAX_FLAGS = 5
MAX_WARNINGS = 10
DEPLOY_LOG_TAIL_CHARS = 1_500
TIERS = ("auto", "review", "excluded")


def _cut(value: Any, limit: int = TEXT_CHARS) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


def _list(value: Any) -> list[Any]:
    return list(value) if isinstance(value, (list, tuple)) else []


def _counts(report: Mapping[str, Any]) -> dict[str, int]:
    proposal = report.get("proposal") or {}
    counts = proposal.get("counts") or {}
    if proposal:
        return {k: int(counts.get(k) or 0) for k in ("auto", "review", "excluded", "conflicts", "flags")}
    # Legacy runs (no v2 proposal): everything selected was picked automatically.
    return {"auto": len(_list(report.get("selected"))), "review": 0, "excluded": 0, "conflicts": 0, "flags": 0}


def slim_summary(report: Mapping[str, Any]) -> dict[str, Any]:
    """One row of the Runs page. Same keys for every run, so Appian can type the list."""
    review = report.get("review") or {}
    return {
        "run_id": report.get("run_id"),
        "ticket_id": report.get("ticket_id"),
        "state": report.get("state"),
        "deploy_state": report.get("deploy_state") or "none",
        "application_name": report.get("application_name"),
        "application_uuid": report.get("application_uuid"),
        "package_name": report.get("package_name"),
        "package_uuid": report.get("package_uuid"),
        "target_env": report.get("target_env"),
        "deploy_target_env": report.get("deploy_target_env"),
        "counts": _counts(report),
        "reviewer": review.get("reviewer"),
        "dry_run": bool(report.get("dry_run")),
        "started_at": report.get("started_at"),
        "finished_at": report.get("finished_at"),
        "deploy_finished_at": report.get("deploy_finished_at"),
        "error": _cut(report.get("error"), STEP_DETAIL_CHARS),
        "error_code": report.get("error_code"),
    }


def _flag(f: Mapping[str, Any]) -> dict[str, Any]:
    return {"code": f.get("code"), "severity": f.get("severity"), "message": _cut(f.get("message")),
            "claimed_by": [_cut(c, 80) for c in _list(f.get("claimed_by"))[:5]]}


def _object(entry: Mapping[str, Any], tier: str) -> dict[str, Any]:
    summary = entry.get("change_summary") or {}
    reasons = [r for r in _list(entry.get("reasons")) if r] or ([entry["reason"]] if entry.get("reason") else [])
    return {
        "uuid": entry.get("uuid"),
        "name": entry.get("name"),
        "type": entry.get("type"),
        "tier": tier,
        "reason": _cut(entry.get("reason") or (reasons[0] if reasons else None)),
        "reasons": [_cut(r) for r in reasons[:MAX_REASONS]],
        "flags": [_flag(f) for f in _list(entry.get("flags"))[:MAX_FLAGS] if isinstance(f, Mapping)],
        "change_text": _cut(summary.get("summary_text") if isinstance(summary, Mapping) else None),
        "origin": entry.get("origin"),
        "confidence": entry.get("confidence"),
        "conflicts": [str(c) for c in _list(entry.get("conflicts"))[:5]],
    }


def _step(step: Mapping[str, Any]) -> dict[str, Any]:
    return {"name": step.get("name"), "status": step.get("status"), "detail": _cut(step.get("detail"), STEP_DETAIL_CHARS),
            "started_at": step.get("started_at"), "finished_at": step.get("finished_at")}


def _drift(deploy_steps: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The latest drift check's list: objects saved after packaging, and whether each was accepted."""
    for step in reversed(list(deploy_steps)):
        if step.get("name") == "drift_check":
            data = step.get("data") or {}
            rows = data.get("drift") if isinstance(data, Mapping) else None
            return [{"uuid": d.get("uuid"), "name": d.get("name"), "reason": _cut(d.get("reason")),
                     "accepted": bool(d.get("accepted"))}
                    for d in _list(rows) if isinstance(d, Mapping)]
    return []


def _conflict(c: Mapping[str, Any]) -> dict[str, Any]:
    obj = c.get("object") or {}
    return {"id": c.get("id"), "uuid": obj.get("uuid"), "name": obj.get("name"), "type": obj.get("type"),
            "kind": c.get("kind"), "severity": c.get("severity"), "reason": _cut(c.get("reason")),
            "claimed_by": [_cut(x, 80) for x in _list(c.get("claimed_by"))[:5]],
            "other_tickets": [_cut(x, 40) for x in _list(c.get("other_tickets"))[:5]]}


def _size(data: Any) -> int:
    return len(json.dumps(data, default=str, separators=(",", ":")).encode("utf-8"))


def slim_detail(report: Mapping[str, Any], *, budget: int = DETAIL_BUDGET_BYTES) -> dict[str, Any]:
    """The Run detail page: steps, objects by tier with reasons and flags, the package, deploy and drift."""
    proposal = report.get("proposal") or {}
    objects: dict[str, list[dict[str, Any]]] = {t: [] for t in TIERS}
    if proposal:
        for tier in TIERS:
            objects[tier] = [_object(e, tier) for e in _list(proposal.get(tier)) if isinstance(e, Mapping)]
    else:
        objects["auto"] = [_object({**s, "reasons": [s.get("reason")]}, "auto")
                           for s in _list(report.get("selected")) if isinstance(s, Mapping)]
    review = report.get("review") or {}
    deploy_steps = [s for s in _list(report.get("deploy_steps")) if isinstance(s, Mapping)]
    deploy_log = report.get("deploy_log")
    detail: dict[str, Any] = {
        **slim_summary(report),
        "seeds": [_cut(s, 120) for s in _list(report.get("seeds"))[:20]],
        "steps": [_step(s) for s in _list(report.get("steps")) if isinstance(s, Mapping)],
        "objects": objects,
        "conflicts": [_conflict(c) for c in _list(proposal.get("conflicts")) if isinstance(c, Mapping)],
        "warnings": [_cut(w) for w in _list(proposal.get("warnings"))[:MAX_WARNINGS]],
        "package_objects": [{"uuid": s.get("uuid"), "name": s.get("name"), "type": s.get("type"), "origin": s.get("origin")}
                            for s in _list(report.get("selected")) if isinstance(s, Mapping)],
        "review": {
            "reviewer": review.get("reviewer"), "at": review.get("at"), "abandoned": bool(review.get("abandoned")),
            "included": len(_list(review.get("include"))), "excluded": len(_list(review.get("exclude"))),
        } if review else None,
        "can_review": report.get("state") == "needs_review",
        "can_deploy": (report.get("state") == "succeeded" and bool(report.get("package_uuid"))
                       and not report.get("dry_run") and report.get("deploy_state") != "running"),
        "deploy": {
            "state": report.get("deploy_state") or "none",
            "target_env": report.get("deploy_target_env"),
            "requested_by": report.get("deploy_requested_by"),
            "started_at": report.get("deploy_started_at"),
            "finished_at": report.get("deploy_finished_at"),
            "error": _cut(report.get("deploy_error"), STEP_DETAIL_CHARS),
            "error_code": report.get("deploy_error_code"),
            "steps": [_step(s) for s in deploy_steps],
            "drift": _drift(deploy_steps),
            "log_tail": deploy_log[-DEPLOY_LOG_TAIL_CHARS:] if isinstance(deploy_log, str) else None,
        },
        "truncated": {t: 0 for t in TIERS},
    }
    return _fit(detail, budget)


def _fit(detail: dict[str, Any], budget: int) -> dict[str, Any]:
    """Trim until the JSON fits: first the left-out list (the longest and least needed), then review, then
    auto, halving each time. What was dropped is counted in `truncated`, so the page can say so."""
    if _size(detail) <= budget:
        return detail
    # Cheap first: excluded objects need only their name and reason.
    for entry in detail["objects"]["excluded"]:
        entry["reasons"], entry["flags"], entry["change_text"], entry["conflicts"] = [], [], None, []
    if detail["deploy"]["log_tail"]:
        detail["deploy"]["log_tail"] = detail["deploy"]["log_tail"][-500:]
    for tier in ("excluded", "review", "auto"):
        rows = detail["objects"][tier]
        while _size(detail) > budget and rows:
            keep = len(rows) // 2
            detail["truncated"][tier] += len(rows) - keep
            del rows[keep:]
        if _size(detail) <= budget:
            return detail
    # Still too big (very long step lists): shorten step details.
    for step in detail["steps"] + detail["deploy"]["steps"]:
        step["detail"] = _cut(step["detail"], 80)
    return detail
