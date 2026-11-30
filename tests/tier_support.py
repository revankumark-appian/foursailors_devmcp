"""Helpers for the Phase 5a tests: scripted histories in both attribution modes, and a proposal builder."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from evidence_support import DEV, OTHER, World, dt, ver
from picker_diff import ChangeSummary
from picker_graph import V2Plan
from picker_intent import IntentCandidate
from picker_tiers import TierConfig, build_proposal
from test_attribution import ALICE, BASELINE, SVC, T0, T1, UNMAPPED, attribute, inv_of  # noqa: F401  (re-exported)

BUFFER = timedelta(minutes=15)


def uaw_world() -> World:
    """Several people saved changes, and Alice (mapped) is this ticket's developer: `user_and_window`."""
    w = World()
    for uuid, name in (("o-seed", "S_Seed"), ("o-text", "S_Text"), ("o-weak", "S_Weak"), ("o-unexpl", "S_Unexpl"),
                       ("o-prec", "S_Prec"), ("o-prec2", "S_Prec2")):
        w.add(uuid, name, "INTERFACE", [ver("1", DEV, "2026-11-24T10:30:00+00:00")])
    # someone else saved first, then Alice: the newest version holds both
    w.add("o-foreign", "S_Foreign", "INTERFACE", [ver("1", OTHER, "2026-11-24T10:20:00+00:00"),
                                                  ver("2", DEV, "2026-11-24T10:34:00+00:00")])
    w.add("o-claimed", "S_Claimed", "INTERFACE", [ver("1", DEV, "2026-11-24T10:35:00+00:00")])
    w.add("o-outside", "S_Outside", "INTERFACE", [ver("1", DEV, "2026-11-20T08:00:00+00:00")])   # Alice, before the work
    w.add("o-system", "S_System", "INTERFACE", [ver("1", SVC, "2026-11-24T10:36:00+00:00")])
    w.add("o-bob", "S_Bob", "INTERFACE", [ver("1", OTHER, "2026-11-24T10:40:00+00:00")])
    w.add("o-test", "S_Thing_test", "INTERFACE", [ver("1", DEV, "2026-11-24T10:37:00+00:00")])
    w.add("o-scratch", "Scratch Pad", "INTERFACE", [ver("1", DEV, "2026-11-24T10:38:00+00:00")])
    return w


def wo_world() -> World:
    """One person saves everything, so identity tells nothing: `window_only`."""
    w = World()
    for uuid, name in (("w-seed", "S_WSeed"), ("w-strong", "S_WStrong"), ("w-weak", "S_WWeak"),
                       ("w-unexpl", "S_WUnexpl"), ("w-prec", "S_WPrec")):
        w.add(uuid, name, "INTERFACE", [ver("1", DEV, "2026-11-24T10:30:00+00:00")])
    w.add("w-predates", "S_WPredates", "INTERFACE", [ver("1", DEV, "2026-11-12T09:00:00+00:00"),
                                                     ver("2", DEV, "2026-11-24T10:31:00+00:00")])
    w.add("w-claimed", "S_WClaimed", "INTERFACE", [ver("1", DEV, "2026-11-24T10:32:00+00:00")])
    return w


def ok_summary(uuid: str, name: str, type_: str = "INTERFACE", **kw: Any) -> ChangeSummary:
    base = dict(summary_text="added text", version_range={"from": None, "to": "1"})
    base.update(kw)
    return ChangeSummary(uuid=uuid, name=name, type=type_, **base)


def cand(uuid: str, name: str, *, pending: bool = True, score: float = 0.9, matched: bool = True,
         eligible: bool = True, strong: bool = True, named: bool = False, type_: str = "INTERFACE") -> IntentCandidate:
    return IntentCandidate(
        uuid=uuid, name=name, type=type_, pending=pending, text_score=score, matched=matched, strong=strong,
        has_change_evidence=eligible, named_in_ticket=named, matched_terms=["x"], evidence_strings=["e"],
        eligible=eligible, eligible_reason="r")


def plan_of(inv: dict[str, Any], *, base: tuple[str, ...] = (), required: tuple[tuple[str, tuple[str, ...]], ...] = (),
            dependents: tuple[str, ...] = (), **lists: Any) -> V2Plan:
    """A V2Plan with the given base objects, required precedents `(uuid, (requirer uuids))` and dependents."""
    def row(u: str, **kw: Any) -> dict[str, Any]:
        return {"uuid": u, "name": inv[u]["name"], "type": inv[u]["type"], **kw}

    p = V2Plan()
    p.base = [row(u, origin="seed", reason="seed") for u in base]
    p.required = [row(u, origin="dependent", reason="required", required_by=[inv[q]["name"] for q in qs],
                      required_by_uuids=list(qs)) for u, qs in required]
    p.included_dependents = [row(u, origin="dependent", reason="dependent") for u in dependents]
    for key, value in lists.items():
        setattr(p, key, value)
    return p


def proposal(attribution, pending, inv, *, plan=None, cands=(), summaries=None, foreign=None, skipped=None, today=None,
             others=(), claims=None, cfg=None, deleted=None, drafts=None, auto_summaries: bool = True):
    summaries = dict(summaries or {})
    if auto_summaries:
        for o in pending.objects:
            summaries.setdefault(o.uuid, ok_summary(o.uuid, o.name, o.type))
    return build_proposal(
        pending=pending, attribution=attribution, inventory=inv, summaries=summaries, foreign_summaries=foreign or {},
        summary_skipped=skipped or {}, intent=SimpleNamespace(candidates=list(cands)), plan=plan or V2Plan(),
        today=today or {}, others=list(others), claims=claims or {}, cfg=cfg or TierConfig(), deleted=deleted,
        draft_warnings=drafts, ended_at=T1, buffer=BUFFER)


def by_name(p) -> dict[str, dict[str, Any]]:
    return {e["name"]: e for e in p.entries()}


def seed_today(*uuids: str, origin: str = "seed") -> dict[str, dict[str, Any]]:
    return {u: {"origin": origin} for u in uuids}
