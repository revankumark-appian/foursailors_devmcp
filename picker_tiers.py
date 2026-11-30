"""detect_conflicts and decide_tiers (object picking v2.1, Phase 5a).

Takes everything the shadow stage already knows (pending objects, who saved what, the
change summaries, the matcher's scores, the reference-graph plan) and turns it into a
PROPOSAL: every object is `auto`, `review` or `excluded`, with the signals that decided
it and a one-line reason. It also lists the conflicts: objects whose pending versions are
not all this ticket's, which Appian would ship whole.

Nothing here calls Appian and nothing here writes. It is pure decision logic over data
that has already been read.

Conflicts (plan 3.7), by attribution mode:

* both modes: a version another ticket has claimed (the claims table; empty until 5b)
* `user_and_window`: a version saved by another user, or by this developer outside the
  work window; a save of mine made after another developer's; another in-flight ticket's
  developer saved it in that ticket's window (`warn`)
* `window_only` (no identity): another in-flight ticket's window overlaps this one on the
  object (`warn`); a pending version that predates this ticket's window and is unclaimed;
  a later save by a different user after mine (the newest version holds both)

Tiers (plan 3.8):

* `auto`: pending, every pending version mine, no conflict, nothing needing a person,
  and corroborated: a pending object the ticket names, or a strong text match against the
  change made in this work (in `window_only` mode only those two count), or a required
  precedent of an `auto` object.
* `review`: anything that needs a person (see `_review_reasons`).
* `excluded`: named in the text but not pending, a dependent unchanged on an additive
  change, a test or scratch object (`TEST_OBJECT_DENYLIST`).

A precedent's tier is the weakest tier of any object that requires it: it never
auto-includes when what needs it is `review`, and it is excluded when only an excluded
object needs it.
"""

from __future__ import annotations

import fnmatch
import os
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping

from picker_evidence import CLAIMED, FOREIGN, MINE, MODE_USER_AND_WINDOW, MODE_WINDOW_ONLY, SYSTEM, UNKNOWN, iso

AUTO, REVIEW, EXCLUDED = "auto", "review", "excluded"
TIER_RANK = {AUTO: 0, REVIEW: 1, EXCLUDED: 2}       # higher is weaker
DEFAULT_DENYLIST = ("*_test*", "*testtt*", "*scratch*")

CONFLICT, WARN = "conflict", "warn"


@dataclass(frozen=True)
class TierConfig:
    """`TEST_OBJECT_DENYLIST`: comma-separated patterns, matched case-insensitively on the object name."""

    denylist: tuple[str, ...] = DEFAULT_DENYLIST

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "TierConfig":
        raw = (env if env is not None else os.environ).get("TEST_OBJECT_DENYLIST")
        if raw is None:
            return cls()
        return cls(denylist=tuple(p.strip() for p in raw.split(",") if p.strip()))

    def match(self, name: str | None) -> str | None:
        if not name:
            return None
        lowered = name.casefold()
        return next((p for p in self.denylist if fnmatch.fnmatchcase(lowered, p.casefold())), None)


def sig(source: str, value: Any, weight: float) -> dict[str, Any]:
    """A signal: where it came from, what it was, and how much it counted."""
    return {"source": source, "value": value, "weight": weight}


def compact_summary(s: Any) -> dict[str, Any] | None:
    if s is None:
        return None
    return {
        "scope": s.scope, "version_range": s.version_range, "status": s.status, "is_new": s.is_new,
        "is_breaking": s.is_breaking, "summary_text": s.summary_text,
        "added_terms": list(s.added_terms[:10]), "removed_terms": list(s.removed_terms[:10]),
        "breaking_reasons": list(s.breaking_reasons), "review_reasons": list(s.review_reasons),
    }


# --------------------------------------------------------------------------- #
# detect_conflicts
# --------------------------------------------------------------------------- #
def _belongs_to(v: Any, claims: Mapping[str, list[dict[str, Any]]], uuid: str) -> str:
    if v.klass == MINE:
        return "this ticket" + (f" ({v.saved_by})" if v.saved_by else "")
    if v.klass == CLAIMED:
        tickets = sorted({str(c.get("ticket_id")) for c in claims.get(uuid, []) if str(c.get("token")) == str(v.token)})
        return "claimed by " + (", ".join(tickets) or "another ticket")
    if v.klass == SYSTEM:
        return f"shared account {v.saved_by}"
    return v.saved_by or "an unknown author"


def detect_conflicts(
    *,
    attribution: Any,
    others: list[Any],                       # other in-progress tickets (ledger InflightRow)
    summaries: Mapping[str, Any],
    foreign_summaries: Mapping[str, Any],
    claims: Mapping[str, list[dict[str, Any]]] | None = None,
    only: set[str] | None = None,
    buffer: timedelta = timedelta(minutes=15),
    ended_at: datetime | None = None,
) -> list[dict[str, Any]]:
    """Every conflict on the objects in `only` (default: all attributed objects)."""
    claims = claims or {}
    mode = attribution.mode
    out: list[dict[str, Any]] = []

    for obj in attribution.objects:
        if only is not None and obj.uuid not in only:
            continue
        versions = obj.versions                                  # newest first
        by_kind: dict[str, dict[str, Any]] = {}

        def add(kind: str, severity: str, reason: str, vs: list[Any], *, tickets: list[str] | None = None,
                signals: list[str] | None = None) -> None:
            entry = by_kind.setdefault(kind, {
                "id": f"{obj.uuid}:{kind}", "object": {"uuid": obj.uuid, "name": obj.name, "type": obj.type},
                "kind": kind, "severity": severity, "mode": mode, "reason": reason, "versions": [],
                "claimed_by": [], "other_tickets": [], "signals": [],
            })
            seen = {(v["token"], v["saved_on"]) for v in entry["versions"]}
            for v in vs:
                key = (v.token, iso(v.saved_on))
                if key not in seen:
                    seen.add(key)
                    entry["versions"].append({
                        "token": v.token, "saved_by": v.saved_by, "saved_on": iso(v.saved_on), "class": v.klass,
                        "belongs_to": _belongs_to(v, claims, obj.uuid)})
            for t in tickets or []:
                if t not in entry["other_tickets"]:
                    entry["other_tickets"].append(t)
            for s in signals or []:
                if s not in entry["signals"]:
                    entry["signals"].append(s)

        claimed = [v for v in versions if v.klass == CLAIMED]
        if claimed:
            tickets = sorted({str(c["ticket_id"]) for v in claimed for c in claims.get(obj.uuid, [])
                              if str(c.get("token")) == str(v.token)})
            add("claimed_by_other_ticket", CONFLICT,
                f"{len(claimed)} pending version(s) are claimed by {', '.join(tickets) or 'another ticket'}; "
                "an export ships the object whole, so this ticket would ship that work too",
                claimed, tickets=tickets, signals=["claimed_by_other"])
            by_kind["claimed_by_other_ticket"]["claimed_by"] = tickets

        mine = [v for v in versions if v.klass == MINE]
        if mode == MODE_USER_AND_WINDOW:
            foreign_users = [v for v in versions if v.klass == FOREIGN and "outside_window" not in v.signals]
            outside = [v for v in versions if v.klass == FOREIGN and "outside_window" in v.signals]
            if foreign_users:
                users = sorted({v.saved_by for v in foreign_users if v.saved_by})
                add("foreign_user", CONFLICT,
                    f"saved by {', '.join(users) or 'someone else'}, who is not a developer on this ticket",
                    foreign_users, signals=["foreign_user"])
            if outside:
                add("outside_window_same_developer", CONFLICT,
                    "saved by this ticket's developer, but outside the work window (another story's work)",
                    outside, signals=["outside_window"])
            later_than_foreign = [m for m in mine for f in versions
                                  if f.klass == FOREIGN and f.saved_on and m.saved_on and f.saved_on < m.saved_on]
            if later_than_foreign:
                add("saved_after_other_developer", CONFLICT,
                    "this ticket's save came after another developer's, so the newest version holds both",
                    later_than_foreign + [f for f in versions if f.klass == FOREIGN], signals=["mine_after_foreign"])
            for other in others:
                users = {d.get("appian") for d in other.developers if d.get("appian")}
                if not users or other.started_at is None:
                    continue
                window_end = (ended_at or datetime.now(other.started_at.tzinfo)) + buffer
                hits = [v for v in versions if v.saved_by in users and v.saved_on
                        and other.started_at - buffer <= v.saved_on <= window_end]
                if hits:
                    add("other_ticket_developer", WARN,
                        f"{other.ticket_id} is in progress and its developer saved this object in that ticket's window",
                        hits, tickets=[other.ticket_id], signals=["other_ticket_window"])
        else:
            predates = [v for v in versions if v.klass == FOREIGN and "predates_window" in v.signals]
            if predates:
                add("predates_window", CONFLICT,
                    f"{len(predates)} pending version(s) were saved before this ticket's work began and nobody has "
                    "claimed them: whose are they?", predates, signals=["predates_window"])
            after = [v for v in versions if v.klass == FOREIGN and "after_window" in v.signals]
            if after:
                add("after_window", CONFLICT,
                    f"{len(after)} pending version(s) were saved after this ticket's work window ended and nobody "
                    "has claimed them: whose are they?", after, signals=["after_window"])
            if obj.overlap_tickets:
                add("window_overlap", WARN,
                    f"{', '.join(obj.overlap_tickets)} is also in progress on this object",
                    [v for v in versions if "overlap" in v.signals] or mine, tickets=list(obj.overlap_tickets),
                    signals=["overlap"])
            for m in mine:                                          # a later save by a different user
                later = [v for v in versions if v.saved_on and m.saved_on and v.saved_on > m.saved_on
                         and v.saved_by and m.saved_by and v.saved_by != m.saved_by and v.klass != SYSTEM]
                if later:
                    add("later_save_by_another_user", CONFLICT,
                        f"{later[0].saved_by} saved after {m.saved_by}; the newest version holds both people's work",
                        [m] + later, signals=["later_other_user"])

        if by_kind:
            other_part = foreign_summaries.get(obj.uuid)
            if other_part is None:
                primary = summaries.get(obj.uuid)
                other_part = primary if primary is not None and primary.scope in ("foreign", "all") else None
            for entry in by_kind.values():
                entry["foreign_change"] = compact_summary(other_part)
                out.append(entry)
    return out


# --------------------------------------------------------------------------- #
# decide_tiers
# --------------------------------------------------------------------------- #
@dataclass
class Proposal:
    mode: str
    mode_reason: str
    auto: list[dict[str, Any]]
    review: list[dict[str, Any]]
    excluded: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    warnings: list[dict[str, Any]]

    def entries(self) -> list[dict[str, Any]]:
        return self.auto + self.review + self.excluded

    def to_dict(self) -> dict[str, Any]:
        return {
            "attribution_mode": self.mode, "attribution_mode_reason": self.mode_reason,
            "auto": self.auto, "review": self.review, "excluded": self.excluded, "conflicts": self.conflicts,
            "warnings": self.warnings,
            "counts": {"auto": len(self.auto), "review": len(self.review), "excluded": len(self.excluded),
                       "conflicts": len(self.conflicts)},
        }


def build_proposal(
    *,
    pending: Any,
    attribution: Any,
    inventory: Mapping[str, Mapping[str, Any]],
    summaries: Mapping[str, Any],
    foreign_summaries: Mapping[str, Any],
    summary_skipped: Mapping[str, str],
    intent: Any,
    plan: Any,
    today: Mapping[str, Mapping[str, Any]],
    others: list[Any],
    claims: Mapping[str, list[dict[str, Any]]],
    cfg: TierConfig,
    deleted: list[dict[str, Any]] | None = None,
    draft_warnings: list[dict[str, Any]] | None = None,
    ended_at: datetime | None = None,
    buffer: timedelta = timedelta(minutes=15),
) -> Proposal:
    pending_by = {o.uuid: o for o in pending.objects}
    attributed = attribution.by_uuid()
    cands = {c.uuid: c for c in intent.candidates} if intent is not None else {}
    window_only = attribution.mode == MODE_WINDOW_ONLY
    unmapped_multi = (any(w.get("code") == "unmapped_developer" for w in attribution.warnings)
                      and len(attribution.observed_users) >= 2)

    base = {r["uuid"]: r for r in plan.base}
    required = {r["uuid"]: r for r in plan.required}
    dependents = {r["uuid"]: r for r in plan.included_dependents}

    def name_of(u: str) -> str:
        return str(inventory.get(u, {}).get("name") or u)

    # -- the universe: everything the proposal speaks about, in a stable order -------------------
    universe: list[str] = []

    def see(u: str | None) -> None:
        if u and u not in universe:
            universe.append(u)

    for u in base:
        see(u)
    for u in required:
        see(u)
    for u in dependents:
        see(u)
    for o in pending.objects:                                            # changed in this work, whatever the ticket says
        av = attributed.get(o.uuid)
        classified = av is not None and any(v.klass != UNKNOWN for v in av.versions)
        if av is None or not classified or any(v.klass == MINE for v in av.versions):
            see(o.uuid)

    conflicts = detect_conflicts(
        attribution=attribution, others=others, summaries=summaries, foreign_summaries=foreign_summaries,
        claims=claims, only=set(universe), ended_at=ended_at, buffer=buffer)
    for c in plan.conflict_candidates:                                   # a foreign precedent (graph stage)
        if c.get("included"):
            continue
        conflicts.append({
            "id": f"{c['uuid']}:foreign_precedent", "object": {"uuid": c["uuid"], "name": c["name"], "type": c["type"]},
            "kind": "foreign_precedent", "severity": CONFLICT, "mode": attribution.mode, "reason": c["reason"],
            "versions": [], "claimed_by": [], "other_tickets": [], "signals": ["foreign_precedent"],
            "classes": c.get("classes", []), "required_by": c.get("required_by"),
            "foreign_change": compact_summary(foreign_summaries.get(c["uuid"]) or summaries.get(c["uuid"])),
        })
    conflicts_by: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in conflicts:
        conflicts_by[c["object"]["uuid"]].append(c)

    needs_by: dict[str, list[dict[str, Any]]] = defaultdict(list)           # requirer -> not-packageable things
    for item in plan.required_but_not_packageable:
        if item.get("required_by_uuid"):
            needs_by[item["required_by_uuid"]].append(item)
    items_by: dict[str, list[dict[str, Any]]] = defaultdict(list)           # review items about an object
    for item in plan.review_items:
        if item.get("object"):
            items_by[item["object"]["uuid"]].append(item)

    draft_by = {w["uuid"]: w for w in (draft_warnings or []) if w.get("uuid")}

    # -- one object, on its own --------------------------------------------------------------
    def own(x: str, *, as_precedent: bool) -> dict[str, Any]:
        meta = inventory.get(x, {})
        name = meta.get("name")
        origin_today = today.get(x, {}).get("origin")
        d: dict[str, Any] = {"uuid": x, "name": name, "type": meta.get("type"), "signals": [], "reasons": [],
                             "notes": [], "warnings": [], "tier": REVIEW, "corroborated": False, "exact": False,
                             "strong_text": False}
        pattern = cfg.match(name)
        if pattern:
            d["signals"].append(sig("denylist", pattern, 1.0))
            d["tier"] = REVIEW if as_precedent else EXCLUDED
            d["reasons"] = [f'matches TEST_OBJECT_DENYLIST pattern "{pattern}"'
                            + ("; another object needs it, so a person decides" if as_precedent else "")]
            return d

        pend = pending_by.get(x)
        cand = cands.get(x)
        if origin_today == "seed":
            d["signals"].append(sig("seed", "named in the ticket", 1.0))
        if cand is not None and cand.matched:
            d["signals"].append(sig("text", {"score": cand.text_score, "strong": cand.strong,
                                             "terms": cand.matched_terms[:6]}, cand.text_score))
        if pend is None:
            if origin_today == "seed":
                d["tier"] = REVIEW
                d["reasons"] = [f"you named {name or x} but it has no unshipped changes"]
            else:
                d["tier"] = EXCLUDED
                d["reasons"] = [f"{name or x} is named in the ticket text but has no unshipped changes"]
            d["signals"].append(sig("pending", False, 0.0))
            return d

        d["signals"].append(sig("pending", [v.token for v in pend.pending], 0.0))
        review: list[str] = []
        av = attributed.get(x)
        if av is not None:
            d["signals"].append(sig("attribution", {"mode": attribution.mode, "counts": av.counts}, 0.0))
            if any(v.klass == SYSTEM for v in av.versions):
                review.append("saved by a shared or system account, so it cannot be attributed to this ticket")
            if any(v.klass == UNKNOWN for v in av.versions):
                review.append("some saves carry no author, so they cannot be attributed")
            if not any(v.klass == MINE for v in av.versions) and not conflicts_by.get(x):
                review.append("none of the pending versions can be placed in this ticket's work")
        for c in conflicts_by.get(x, []):
            d["signals"].append(sig("conflict", c["kind"], 1.0))
            review.append(f"{c['severity']}: {c['reason']}")
        if unmapped_multi:
            review.append("the developer is not mapped to an Appian user while several people saved changes")
        s = summaries.get(x)
        if s is None:
            review.append(f"no change summary ({summary_skipped.get(x, 'it could not be read')}), so the change "
                          "cannot be described")
        else:
            d["signals"].append(sig("change", s.summary_text, 0.0))
            if s.status == "unavailable":
                review.append(f"the change could not be read ({s.summary_text})")
            review += [r for r in s.review_reasons if r not in review]
        t = d["type"]
        if t == "DATA_TYPE" and not any("DB scripts" in r for r in review):
            review.append("custom data type changed; it may need DB scripts")
        if t == "DATA_STORE":
            review.append("data store changed; it may need DB scripts")
        if t == "SITE":
            review.append("site changed; review its pages and navigation")
        if t == "CONSTANT" and s is not None and not s.is_new and not any("customization" in r for r in review):
            review.append("constant changed; it may need an import customization file")
        if pend.never_published:
            review.append("process model was never published; the draft will NOT ship as a published version")
            d["warnings"].append("draft-only process model: the draft will NOT ship as a published version")
        if x in draft_by:
            d["warnings"].append("unpublished process model changes are newer than the published version and will NOT ship")
        for item in needs_by.get(x, []):
            review.append(item["reason"])
        for item in items_by.get(x, []):
            review.append(item["reason"])

        explicit = origin_today == "seed"
        strong = bool(cand and cand.strong)
        text_ok = bool(cand and cand.eligible)
        d["strong_text"] = strong
        d["exact"] = explicit and not review
        if review:
            d["tier"], d["reasons"] = REVIEW, review
            return d
        if as_precedent:
            d["tier"], d["reasons"] = AUTO, ["pending and this ticket's"]          # the inheritance rule decides
            return d
        corroborated = explicit or strong if window_only else explicit or text_ok
        d["corroborated"] = corroborated
        d["needs_corroboration"] = not corroborated          # a required precedent of an auto object can still supply it
        if corroborated:
            d["tier"] = AUTO
            how = ("named in the ticket and pending" if explicit else
                   "strong text match against the change made in this work" if strong else
                   "the ticket text matches the change made in this work")
            d["reasons"] = [f"{how}; every pending version is this ticket's and there is no conflict"]
        elif cand is not None and cand.eligible and window_only:
            d["reasons"] = [f"weak: the ticket matches (score {cand.text_score}) but not strongly, and without user "
                            "identity a strong match is required"]
        elif cand is not None and cand.matched:
            d["reasons"] = ["text-only evidence: the ticket matches by name or description, not by what changed"]
        else:
            d["reasons"] = ["unexplained: changed in this work, but nothing in the ticket explains it"]
        return d

    decisions = {x: own(x, as_precedent=(x in required and x not in base)) for x in universe}

    # -- a precedent is as weak as the weakest object that needs it ---------------------------------
    parents = {u: list(r.get("required_by_uuids", [])) for u, r in required.items() if u not in base}
    final = {u: d["tier"] for u, d in decisions.items()}
    changed = True
    while changed:
        changed = False
        for p, ps in parents.items():
            weakest = max([final[p]] + [final[q] for q in ps if q in final], key=TIER_RANK.get)
            if weakest != final[p]:
                final[p], changed = weakest, True
    for p, ps in parents.items():
        d = decisions[p]
        own_tier, tier = d["tier"], final[p]
        names = ", ".join(name_of(q) for q in ps)
        if tier == AUTO:
            d["reasons"] = [f"required by {names}, which {'is' if len(ps) == 1 else 'are'} auto"]
            d["signals"].append(sig("precedent_of_auto", [name_of(q) for q in ps], 1.0))
        elif tier != own_tier:                      # a requirer is weaker than the precedent itself
            culprit = next(q for q in ps if final.get(q) == tier)
            d["reasons"] = [f"required by {name_of(culprit)}, which is {tier}; a precedent is only as strong as "
                            "what needs it"]
            d["signals"].append(sig("weakest_requirer", {"object": name_of(culprit), "tier": tier}, 1.0))
        else:
            d["signals"].append(sig("precedent_of", [name_of(q) for q in ps], 0.0))
        d["tier"] = tier

    # -- an object that is picked in its own right but nothing explains is corroborated when an auto
    #    object requires it ("or being a required precedent of an auto object") --------------------
    base_requirers = {u: list(r.get("required_by_uuids", [])) for u, r in base.items() if r.get("required_by_uuids")}
    changed = True
    while changed:
        changed = False
        for u, qs in base_requirers.items():
            d = decisions[u]
            if d.get("needs_corroboration") and final[u] == REVIEW and any(final.get(q) == AUTO for q in qs):
                boss = [q for q in qs if final.get(q) == AUTO]
                d["tier"] = final[u] = AUTO
                d["reasons"] = [f"required by {', '.join(name_of(q) for q in boss)}, which "
                                f"{'is' if len(boss) == 1 else 'are'} auto; every pending version is this ticket's "
                                "and there is no conflict"]
                d["signals"].append(sig("precedent_of_auto", [name_of(q) for q in boss], 1.0))
                d["via_precedent"] = True
                changed = True

    # -- entries -----------------------------------------------------------------------------
    def origin_of(x: str, d: dict[str, Any]) -> str:
        if x in parents or x in dependents or d.get("via_precedent"):
            return "dependent"
        today_origin = today.get(x, {}).get("origin")
        if today_origin == "seed":
            return "seed"
        return "inferred"

    def confidence(x: str, d: dict[str, Any]) -> str:
        if d["tier"] == AUTO:
            return "exact" if d["exact"] else "high"
        if d["tier"] == REVIEW:
            return "medium" if any(s["source"] in ("seed", "text") for s in d["signals"]) else "low"
        return "low"

    entries: dict[str, dict[str, Any]] = {}
    for x in universe:
        d = decisions[x]
        s = summaries.get(x)
        entries[x] = {
            "uuid": x, "name": d["name"], "type": d["type"], "tier": d["tier"], "reason": d["reasons"][0],
            "reasons": d["reasons"], "signals": d["signals"], "origin": origin_of(x, d), "confidence": confidence(x, d),
            "change_summary": compact_summary(s), "conflicts": [c["id"] for c in conflicts_by.get(x, [])],
            "notes": d["notes"], "warnings": d["warnings"],
            **({"required_by": [name_of(q) for q in parents[x]]} if x in parents else {}),
        }

    def extra(uuid: str | None, name: str | None, type_: str | None, tier: str, reason: str,
              signals: list[dict[str, Any]], **more: Any) -> None:
        key = uuid or f"{type_}:{name}"
        if key in entries:
            return
        entries[key] = {"uuid": uuid, "name": name, "type": type_, "tier": tier, "reason": reason, "reasons": [reason],
                        "signals": signals, "origin": "dependent", "confidence": "low", "change_summary": None,
                        "conflicts": [c["id"] for c in conflicts_by.get(uuid or "", [])], "notes": [], "warnings": [],
                        **more}

    for r in plan.excluded_dependents:
        extra(r["uuid"], r["name"], r["type"], EXCLUDED, r["reason"], [sig("dependent_of", r.get("dependent_of"), 0.0)])
    for item in plan.review_items:
        o = item.get("object")
        if o:
            extra(o["uuid"], o["name"], o["type"], REVIEW, item["reason"], [sig(item["kind"], item.get("related_to"), 1.0)])
    for item in plan.required_but_not_packageable:
        extra(item.get("uuid"), item.get("name"), item.get("type"), REVIEW, item["reason"],
              [sig("required_but_not_packageable", item.get("kind"), 1.0)], required_by=item.get("required_by"))
    for c in plan.conflict_candidates:
        if not c.get("included"):
            extra(c["uuid"], c["name"], c["type"], REVIEW, c["reason"], [sig("conflict", "foreign_precedent", 1.0)])
    for c in (intent.candidates if intent is not None else []):
        if not c.pending and c.matched and c.uuid not in entries:
            reason = (f"{c.name} is named in the ticket text but has no unshipped changes"
                      if c.named_in_ticket else f"{c.name} matches the ticket text but has no unshipped changes")
            pattern = cfg.match(c.name)
            extra(c.uuid, c.name, c.type, EXCLUDED, reason,
                  [sig("text", c.text_score, c.text_score), sig("pending", False, 0.0)]
                  + ([sig("denylist", pattern, 1.0)] if pattern else []))
    for gone in deleted or []:
        extra(gone["uuid"], gone.get("name"), gone.get("type"), REVIEW,
              f"{gone.get('name') or gone['uuid']} was shipped before but is no longer in the application (deleted?); "
              "the target still has it", [sig("deleted_from_inventory", gone.get("shipped_token"), 1.0)])

    for e in entries.values():                           # the denylist also applies to objects that only appear as context
        pattern = cfg.match(e["name"])
        if pattern and e["tier"] == AUTO:
            e["tier"], e["reason"], e["reasons"] = REVIEW, f'matches TEST_OBJECT_DENYLIST pattern "{pattern}"', [
                f'matches TEST_OBJECT_DENYLIST pattern "{pattern}"']

    ordered = list(entries.values())
    warnings: list[dict[str, Any]] = []
    for e in ordered:
        for w in e["warnings"]:
            warnings.append({"object": e["name"] or e["uuid"], "message": w})
    return Proposal(
        mode=attribution.mode, mode_reason=attribution.mode_reason,
        auto=[e for e in ordered if e["tier"] == AUTO], review=[e for e in ordered if e["tier"] == REVIEW],
        excluded=[e for e in ordered if e["tier"] == EXCLUDED], conflicts=conflicts, warnings=warnings)
