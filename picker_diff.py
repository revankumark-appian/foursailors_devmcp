"""Change summaries for object picking (plan v2.1, Phase 3, shadow mode).

Turns "this object has pending versions" into "this is what actually changed",
so ticket text can be matched against it (`picker_intent.py`).

For each pending object the engine reads two versions through the Dev MCP
getters, using the version tokens from Phase 2:

* **new**: the newest pending, non-draft version that is this ticket's (or the
  newest pending one when none is attributed to it). A process model that was
  never published has only a draft, so its current definition is read.
* **old**: the version just before the first pending one (the shipped or
  baseline version). With no earlier version the object is new.

and builds a `ChangeSummary`. Everything here is read-only and sequential, and
nothing changes which objects are picked.

Rules this module keeps (spike findings):

* An expression getter with an empty body writes **no file** and returns **no
  `expressionFilePath`**. A missing key means an empty body. A file is only read
  when the response names it, each call writes to a fresh path in a per-run temp
  directory, and a pre-existing file at that path is deleted first, so a stale
  file is never read.
* Record field references are bound by UUID and re-rendered, so a field rename
  (or an object rename) is **not** breaking. Removals, type changes and removed
  or retyped rule and interface inputs are.
* A custom data type has no history, so its summary says the details are
  unavailable. Unknown is treated as breaking until verified.
* References are extracted with string literals blanked, so a `cons!` inside a
  string (spike 2) is not a reference.
"""

from __future__ import annotations

import difflib
import itertools
import json
import logging
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping

from appian_mcp_client import McpToolError

log = logging.getLogger("appian.diff")

# Getter per object type. All accept a `version` argument (verified live for
# constants and integrations on 26.6.110; web APIs per the tool schema).
GETTERS: dict[str, str] = {
    "INTERFACE": "getInterface",
    "EXPRESSION_RULE": "getExpressionRule",
    "RECORD_TYPE": "getRecordType",
    "PROCESS_MODEL": "getProcessModel",
    "CONSTANT": "getConstant",
    "INTEGRATION": "getIntegration",
    "WEB_API": "getWebApi",
}
# Getters that write the expression body to `expressionFilePath`.
EXPRESSION_GETTER_TYPES = frozenset({"INTERFACE", "EXPRESSION_RULE", "WEB_API"})

PREVIEW_ITEMS = 20       # how much of a new object's definition is summarized
MAX_TERMS = 60           # cap per added/removed term list
MAX_LITERAL_CHARS = 160

# Keys of a getter response that are bookkeeping, not definition.
_IGNORED_KEYS = frozenset({"_rest", "versionId", "expressionFilePath", "schema", "isPublic"})
# Integration and web API keys that describe what comes back (output shape).
_OUTPUT_SHAPE_RE = re.compile(r"respon|output|result|return|errorhandling|parsing", re.IGNORECASE)
# Process model node types of built-in smart services look like `core.0`, `internal.16`.
_BUILTIN_NODE_RE = re.compile(r"^(core|internal)\.\d+$")


class DiffError(RuntimeError):
    """A definition could not be read in a form the diff understands."""


# --------------------------------------------------------------------------- #
# Reading a SAIL expression
# --------------------------------------------------------------------------- #
def scan_sail(text: str) -> tuple[str, list[str]]:
    """Split an expression into `(code, string_literals)`.

    `code` is the expression with every string literal replaced by `""` and every
    `/* comment */` removed, so what is left can be searched for references
    without finding one inside text. `""` inside a literal is an escaped quote.
    Single-quoted names (`'recordType!{...}Project'`) are references, not
    strings, and stay in `code`.
    """
    out: list[str] = []
    literals: list[str] = []
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j, buf = i + 1, []
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(text[j])
                j += 1
            literals.append("".join(buf))
            out.append('""')
            i = j + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            out.append(" ")
        else:
            out.append(c)
            i += 1
    return "".join(out), literals


_UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_RECORD_RE = re.compile(rf"recordType!\{{({_UUID})\}}({_NAME})")
_FIELD_RE = re.compile(rf"\.(fields|relationships)\.\{{({_UUID})\}}({_NAME})")
_CONS_RE = re.compile(rf"(?<![A-Za-z0-9_])cons!({_NAME})")
_RULE_RE = re.compile(rf"(?<![A-Za-z0-9_])rule!({_NAME})")
_TYPE_RE = re.compile(rf"(?<![A-Za-z0-9_])type!(?:\{{([^}}\s]+)\}})?({_NAME})")
_RI_RE = re.compile(rf"(?<![A-Za-z0-9_])ri!({_NAME})")


def extract_references(code: str) -> list[dict[str, Any]]:
    """References found in `code` (output of `scan_sail`), without duplicates.

    Each is `{kind, uuid, name, ns}`: `recordType` and the `recordTypeField` /
    `recordTypeRelationship` that follow it carry a UUID; `constant`, `rule` and
    `type` are known by name only (`ns` is the data type namespace).
    """
    refs: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, uuid: str | None, name: str, ns: str | None = None) -> None:
        key = (kind, (uuid or name).casefold())
        if key in seen:
            return
        seen.add(key)
        refs.append({"kind": kind, "uuid": uuid, "name": name, "ns": ns})

    for m in _RECORD_RE.finditer(code):
        add("recordType", m.group(1), m.group(2))
    for m in _FIELD_RE.finditer(code):
        add("recordTypeField" if m.group(1) == "fields" else "recordTypeRelationship", m.group(2), m.group(3))
    for m in _CONS_RE.finditer(code):
        add("constant", None, m.group(1))
    for m in _RULE_RE.finditer(code):
        add("rule", None, m.group(1))
    for m in _TYPE_RE.finditer(code):
        add("type", None, m.group(2), m.group(1))
    return refs


def extract_inputs(code: str) -> list[str]:
    """Names used as `ri!name`, in order of first use."""
    return list(dict.fromkeys(m.group(1) for m in _RI_RE.finditer(code)))


_CALL_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:![A-Za-z_][A-Za-z0-9_]*)?(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
# Components and parameters that say nothing about what a screen shows.
_CONTEXT_NOISE_COMPONENTS = frozenset({
    "a!localvariables", "a!foreach", "a!save", "a!map", "a!match", "a!httpresponse", "a!queryrecordtype",
    "a!queryfilter", "a!pagingInfo".lower(), "a!sortinfo", "a!refreshvariable", "a!defaultvalue",
})
_CONTEXT_NOISE_PARAMS = frozenset({"id", "key", "name", "uuid", "type", "style", "size", "width", "align", "marginabove",
                                   "marginbelow", "color", "showwhen", "validations", "saveinto", "requirednessmessage"})


def literal_contexts(text: str) -> dict[str, list[tuple[str | None, str | None]]]:
    """For each string literal: the component and parameter that hold it.

    `a!textField(label: "Name")` gives `{"Name": [("a!textField", "label")]}`. The
    nearest enclosing `a!` component is used, with the parameter that was last named
    inside it, so `label: if(x, "A", "B")` still reports `label`. Single-quoted
    reference names and comments are skipped. The literal text is normalised the way
    `_clean_literals` does (whitespace collapsed, capped), so the two line up.
    """
    stack: list[list[str | None]] = []          # [component, parameter]
    found: dict[str, list[tuple[str | None, str | None]]] = defaultdict(list)
    i, n = 0, len(text or "")
    text = text or ""

    def context() -> tuple[str | None, str | None]:
        for comp, param in reversed(stack):
            if comp and comp.startswith("a!"):
                return comp, param
        return None, None

    while i < n:
        c = text[i]
        if c == '"':
            j, buf = i + 1, []
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        buf.append('"')
                        j += 2
                        continue
                    break
                buf.append(text[j])
                j += 1
            lit = " ".join("".join(buf).split())[:MAX_LITERAL_CHARS]
            if lit and re.search(r"[A-Za-z]", lit):
                found[lit].append(context())
            i = j + 1
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
        elif c == "'":
            end = text.find("'", i + 1)
            i = n if end == -1 else end + 1
        elif c.isalpha() or c == "_":
            m = _CALL_IDENT_RE.match(text, i)
            ident, k = m.group(0), m.end()
            p = k
            while p < n and text[p].isspace():
                p += 1
            if p < n and text[p] == "(":
                stack.append([ident, None])
                i = p + 1
            elif p < n and text[p] == ":" and not text.startswith("::", p) and stack:
                stack[-1][1] = ident
                i = p + 1
            else:
                i = k
        elif c == "(":
            stack.append([None, None])
            i += 1
        elif c == ")":
            if stack:
                stack.pop()
            i += 1
        else:
            i += 1
    return dict(found)


def context_terms_for(literals_by_expression: list[tuple[list[str], str]]) -> list[str]:
    """Context terms for literals: `[(literals, expression_they_live_in), ...]`.

    "text field" and "label" for a literal in `a!textField(label: ...)`. Structural
    components (`a!localVariables`, `a!forEach`...) and parameters (`id`, `style`...) are left out.
    """
    out: list[str] = []
    for literals, expression in literals_by_expression:
        contexts = literal_contexts(expression)
        for lit in literals:
            for comp, param in contexts.get(lit, []):
                if comp and comp.lower() not in _CONTEXT_NOISE_COMPONENTS:
                    out.append(" ".join(re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", comp[2:])).lower())
                if param and param.lower() not in _CONTEXT_NOISE_PARAMS:
                    out.append(" ".join(re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", param)).lower())
    return _uniq([t for t in out if t])


_RULE_TARGET_TYPES = frozenset({"EXPRESSION_RULE", "INTERFACE", "INTEGRATION", "DECISION"})


def resolve_references(
    refs: list[dict[str, Any]], inventory: Mapping[str, Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Resolve references against the application inventory.

    Record types by UUID; constants, rules and data types by name (a name that
    matches more than one object is `ambiguous`, never guessed). Field and
    relationship references name a part of a record type, so they have no
    inventory object (`resolved` is None). This is extraction only; the
    reference graph is Phase 4.
    """
    by_name: dict[str, list[tuple[str, str | None]]] = defaultdict(list)
    for uuid, meta in inventory.items():
        name = meta.get("name")
        if name:
            by_name[str(name).casefold()].append((uuid, meta.get("type")))

    out: list[dict[str, Any]] = []
    for ref in refs:
        kind = ref["kind"]
        entry: dict[str, Any] = {
            "kind": kind, "ref": ref["uuid"] or ref["name"], "name": ref["name"],
            "resolved_uuid": None, "resolved": None,
        }
        if kind == "recordType":
            meta = inventory.get(ref["uuid"])
            if meta is not None and meta.get("type") == "RECORD_TYPE":
                entry.update(resolved_uuid=ref["uuid"], name=meta.get("name") or ref["name"], resolved=True)
            else:
                entry["resolved"] = False
        elif kind in ("constant", "rule", "type"):
            wanted = {"constant": {"CONSTANT"}, "rule": _RULE_TARGET_TYPES, "type": {"DATA_TYPE"}}[kind]
            hits: list[str] = []
            if kind == "type" and ref.get("ns"):
                qualified = "{" + ref["ns"] + "}" + ref["name"]
                if qualified in inventory:
                    hits = [qualified]
            if not hits:
                hits = [u for u, t in by_name.get(ref["name"].casefold(), []) if t in wanted]
            if len(hits) == 1:
                entry.update(resolved_uuid=hits[0], resolved=True)
            else:
                entry["resolved"] = False
                if len(hits) > 1:
                    entry["ambiguous"] = True
        out.append(entry)
    return out


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _loc(value: Any) -> str | None:
    """Appian returns some names as `{locale: text}`; take the first."""
    if isinstance(value, dict):
        return next((v for v in value.values() if isinstance(v, str)), None)
    return value if isinstance(value, str) else None


def _uniq(items: list[Any]) -> list[Any]:
    return list(dict.fromkeys(items))


def _clean_literals(literals: list[str]) -> list[str]:
    """Literals worth matching text against: they contain a letter, and are not huge."""
    out = []
    for lit in literals:
        text = " ".join(lit.split())
        if text and re.search(r"[A-Za-z]", text):
            out.append(text[:MAX_LITERAL_CHARS])
    return out


def multiset_diff(old: list[str], new: list[str]) -> tuple[list[str], list[str]]:
    """`(added, removed)` between two lists, counting repeats and keeping order."""
    left = Counter(old)
    added: list[str] = []
    for item in new:
        if left[item] > 0:
            left[item] -= 1
        else:
            added.append(item)
    right = Counter(new)
    removed: list[str] = []
    for item in old:
        if right[item] > 0:
            right[item] -= 1
        else:
            removed.append(item)
    return added, removed


def _cap(items: list[str]) -> list[str]:
    return _uniq([i for i in items if i])[:MAX_TERMS]


def _quote_list(items: list[str], limit: int = 6) -> str:
    shown = ", ".join(f'"{i}"' for i in items[:limit])
    return shown + (f" and {len(items) - limit} more" if len(items) > limit else "")


def flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    """Flatten nested dicts to `{"a.b": leaf}`. Lists are compared whole, as JSON."""
    out: dict[str, Any] = {}
    if isinstance(value, dict):
        for key, inner in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(inner, dict):
                out.update(flatten(inner, path))
            elif isinstance(inner, list):
                out[path] = json.dumps(inner, sort_keys=True, default=str)
            else:
                out[path] = inner
    return out


# --------------------------------------------------------------------------- #
# The summary
# --------------------------------------------------------------------------- #
@dataclass
class ChangeSummary:
    """What changed in one object, in terms a ticket can be matched against."""

    uuid: str
    name: str | None
    type: str | None
    status: str = "ok"                       # ok | unavailable
    is_new: bool = False
    is_breaking: bool = False
    version_range: dict[str, str | None] = field(default_factory=lambda: {"from": None, "to": None})
    added_terms: list[str] = field(default_factory=list)
    removed_terms: list[str] = field(default_factory=list)
    referenced_identifiers: list[dict[str, Any]] = field(default_factory=list)
    summary_text: str = ""
    breaking_reasons: list[str] = field(default_factory=list)
    review_reasons: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)
    # Which saves this summary covers: "mine" (versions attributed to the ticket),
    # "foreign" (everyone else's), or "all" (attribution was not available).
    scope: str = "mine"
    # The string-literal values among added_terms / removed_terms (displayed text,
    # values). They match a ticket on whole words or whole phrases only, never by synonym.
    added_literals: list[str] = field(default_factory=list)
    removed_literals: list[str] = field(default_factory=list)
    # The component and parameter that hold the literals ("text field", "label").
    context_terms: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid, "name": self.name, "type": self.type, "status": self.status,
            "scope": self.scope,
            "is_new": self.is_new, "is_breaking": self.is_breaking, "version_range": self.version_range,
            "added_terms": self.added_terms, "removed_terms": self.removed_terms,
            "added_literals": self.added_literals, "removed_literals": self.removed_literals,
            "context_terms": self.context_terms,
            "referenced_identifiers": self.referenced_identifiers, "summary_text": self.summary_text,
            "breaking_reasons": self.breaking_reasons, "review_reasons": self.review_reasons,
            "details": self.details,
        }


@dataclass
class Definition:
    """One version of an object, as read from a getter."""

    data: dict[str, Any]
    expression: str = ""
    token: str | None = None


def unavailable_summary(
    uuid: str, name: str | None, obj_type: str | None, reason: str, *,
    version_range: dict[str, str | None] | None = None, review: str | None = None,
    breaking_reason: str | None = None, details: dict[str, Any] | None = None,
) -> ChangeSummary:
    """A summary for an object whose details cannot be read.

    Unknown counts as breaking until verified (v2.1 decision 5), and always goes
    to review: the engine does not guess what it cannot see.
    """
    return ChangeSummary(
        uuid=uuid, name=name, type=obj_type, status="unavailable", is_breaking=True,
        version_range=version_range or {"from": None, "to": None},
        summary_text=f"changed, details unavailable: {reason}",
        breaking_reasons=[breaking_reason or "details unavailable, so breaking changes cannot be ruled out"],
        review_reasons=[review or f"details unavailable: {reason}"],
        details=dict(details or {}, unavailable=reason),
    )


# --------------------------------------------------------------------------- #
# Inputs (interfaces, rules, integrations)
# --------------------------------------------------------------------------- #
def _input_map(data: Mapping[str, Any]) -> dict[str, tuple[str | None, bool]]:
    out: dict[str, tuple[str | None, bool]] = {}
    for item in data.get("inputs") or []:
        if isinstance(item, dict) and item.get("name"):
            out[str(item["name"])] = (item.get("type"), bool(item.get("multiple")))
    return out


def diff_inputs(old: Mapping[str, Any] | None, new: Mapping[str, Any]) -> dict[str, Any]:
    """Added, removed and retyped inputs. A rename shows as removed plus added."""
    before = _input_map(old) if old is not None else {}
    after = _input_map(new)
    return {
        "added": [n for n in after if n not in before],
        "removed": [n for n in before if n not in after],
        "type_changed": [
            {"name": n, "from": before[n][0], "to": after[n][0]}
            for n in after if n in before and before[n] != after[n]
        ],
    }


def _input_breaking(delta: Mapping[str, Any]) -> list[str]:
    reasons = [f'input "{n}" was removed or renamed' for n in delta["removed"]]
    reasons += [f'input "{c["name"]}" changed type ({c["from"]} to {c["to"]})' for c in delta["type_changed"]]
    return reasons


def _line_stats(old_text: str, new_text: str) -> dict[str, int]:
    lines = difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), lineterm="", n=0)
    added = removed = 0
    for line in lines:
        if line.startswith(("+++", "---", "@@")):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {"lines_added": added, "lines_removed": removed}


# --------------------------------------------------------------------------- #
# Interface, expression rule, web API
# --------------------------------------------------------------------------- #
def summarize_expression_object(
    obj_type: str, uuid: str, name: str | None, old: Definition | None, new: Definition,
    inventory: Mapping[str, Mapping[str, Any]],
) -> ChangeSummary:
    """Interfaces and expression rules (and the expression of a web API)."""
    new_code, new_lits = scan_sail(new.expression)
    old_code, old_lits = scan_sail(old.expression) if old is not None else ("", [])
    added_lits, removed_lits = multiset_diff(_clean_literals(old_lits), _clean_literals(new_lits))
    refs_now = extract_references(new_code)
    refs_before = extract_references(old_code)
    before_keys = {(r["kind"], (r["uuid"] or r["name"]).casefold()) for r in refs_before}
    now_keys = {(r["kind"], (r["uuid"] or r["name"]).casefold()) for r in refs_now}
    added_refs = [r for r in refs_now if (r["kind"], (r["uuid"] or r["name"]).casefold()) not in before_keys]
    removed_refs = [r for r in refs_before if (r["kind"], (r["uuid"] or r["name"]).casefold()) not in now_keys]

    delta = diff_inputs(old.data if old is not None else None, new.data)
    summary = ChangeSummary(
        uuid=uuid, name=name, type=obj_type, is_new=old is None,
        version_range={"from": old.token if old else None, "to": new.token},
        referenced_identifiers=resolve_references(refs_now, inventory),
    )
    summary.added_terms = _cap(added_lits + delta["added"])
    summary.removed_terms = _cap(removed_lits + delta["removed"])
    summary.added_literals = _cap(added_lits)
    summary.removed_literals = _cap(removed_lits)
    summary.context_terms = context_terms_for([
        (added_lits, new.expression), (removed_lits, old.expression if old is not None else ""),
    ])
    stats = _line_stats(old.expression if old else "", new.expression)
    summary.details = {
        "inputs": delta, **stats,
        "added_literals": added_lits[:MAX_TERMS], "removed_literals": removed_lits[:MAX_TERMS],
        "added_references": [f'{r["kind"]}:{r["name"]}' for r in added_refs],
        "removed_references": [f'{r["kind"]}:{r["name"]}' for r in removed_refs],
        "empty_body": not new.expression.strip(),
    }
    parts: list[str] = []
    if old is None:
        summary.added_terms = _cap(
            [str(name or "")] + _clean_literals(new_lits) + [n for n in _input_map(new.data)]
        )
        summary.added_literals = _cap(_clean_literals(new_lits))
        summary.context_terms = context_terms_for([(summary.added_literals, new.expression)])
        lines = new.expression.splitlines()
        summary.details["preview_lines"] = len(lines[:PREVIEW_ITEMS])
        parts.append(f"new {obj_type.lower().replace('_', ' ')}, {len(lines)} line(s)")
        if _input_map(new.data):
            parts.append("inputs " + _quote_list(list(_input_map(new.data))))
    else:
        summary.breaking_reasons = _input_breaking(delta)
        summary.is_breaking = bool(summary.breaking_reasons)
        if added_lits:
            parts.append("added text " + _quote_list(added_lits))
        if removed_lits:
            parts.append("removed text " + _quote_list(removed_lits))
        if delta["added"]:
            parts.append("added input " + _quote_list(delta["added"]))
        if delta["removed"]:
            parts.append("removed input " + _quote_list(delta["removed"]))
        for c in delta["type_changed"]:
            parts.append(f'input "{c["name"]}" changed type')
        if added_refs:
            parts.append("now uses " + _quote_list([r["name"] for r in added_refs]))
        if removed_refs:
            parts.append("no longer uses " + _quote_list([r["name"] for r in removed_refs]))
        if not parts:
            parts.append(
                f"expression changed ({stats['lines_added']} line(s) added, {stats['lines_removed']} removed)"
                if stats["lines_added"] or stats["lines_removed"] else "no readable change in the definition"
            )
    if obj_type == "WEB_API" and old is not None and (stats["lines_added"] or stats["lines_removed"]):
        summary.review_reasons.append("web API definition changed; its output shape may have changed")
    summary.summary_text = "; ".join(parts)
    return summary


# --------------------------------------------------------------------------- #
# Record type
# --------------------------------------------------------------------------- #
def _rt_fields(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(f["uuid"]): f for f in data.get("fields") or [] if isinstance(f, dict) and f.get("uuid")}


def _rt_relationships(data: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(r["relationshipUuid"]): r
        for r in data.get("relationships") or [] if isinstance(r, dict) and r.get("relationshipUuid")
    }


def diff_record_type(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Fields (by uuid), relationships, list columns, source, security and metadata."""
    f_old, f_new = _rt_fields(old), _rt_fields(new)
    fields: dict[str, list[Any]] = {"added": [], "removed": [], "renamed": [], "type_changed": [], "label_changed": []}
    for uuid, f in f_new.items():
        if uuid not in f_old:
            fields["added"].append({"uuid": uuid, "name": f.get("fieldName"), "label": f.get("displayName"),
                                    "type": f.get("fieldType")})
            continue
        before = f_old[uuid]
        if before.get("fieldName") != f.get("fieldName"):
            fields["renamed"].append({"uuid": uuid, "from": before.get("fieldName"), "to": f.get("fieldName")})
        if before.get("fieldType") != f.get("fieldType"):
            fields["type_changed"].append({"uuid": uuid, "name": f.get("fieldName"),
                                           "from": before.get("fieldType"), "to": f.get("fieldType")})
        if before.get("displayName") != f.get("displayName"):
            fields["label_changed"].append({"uuid": uuid, "name": f.get("fieldName"),
                                            "from": before.get("displayName"), "to": f.get("displayName")})
    for uuid, f in f_old.items():
        if uuid not in f_new:
            fields["removed"].append({"uuid": uuid, "name": f.get("fieldName"), "label": f.get("displayName")})

    # The Dev MCP's getRecordType leaves `relationships` out entirely when it reads a past `version` (the
    # current version has it). A missing key is "not reported", not "none": comparing it against the
    # other side would report every relationship as added (or removed). Compare only when both sides
    # report them; otherwise mark the comparison as not made.
    rels_known = "relationships" in old and "relationships" in new
    r_old = _rt_relationships(old) if rels_known else {}
    r_new = _rt_relationships(new) if rels_known else {}
    relationships: dict[str, Any] = {"added": [], "removed": [], "changed": [], "compared": rels_known}
    for uuid, r in r_new.items():
        if uuid not in r_old:
            relationships["added"].append({"uuid": uuid, "name": r.get("relationshipName"),
                                           "type": r.get("relationshipType"), "target": r.get("targetRecordTypeUuid")})
        else:
            before = r_old[uuid]
            keys = ("relationshipName", "relationshipType", "targetRecordTypeUuid")
            if any(before.get(k) != r.get(k) for k in keys):
                relationships["changed"].append({"uuid": uuid, "from": before.get("relationshipName"),
                                                 "to": r.get("relationshipName")})
    for uuid, r in r_old.items():
        if uuid not in r_new:
            relationships["removed"].append({"uuid": uuid, "name": r.get("relationshipName")})

    cols_old, cols_new = list(old.get("listColumns") or []), list(new.get("listColumns") or [])
    list_columns = {
        "added": [c for c in cols_new if c not in cols_old],
        "removed": [c for c in cols_old if c not in cols_new],
    }
    source_keys = ("sourceType", "tableName", "dataSourceName")
    source = {k: {"from": old.get(k), "to": new.get(k)} for k in source_keys if old.get(k) != new.get(k)}
    security_changed = json.dumps(old.get("securityRules"), sort_keys=True, default=str) != json.dumps(
        new.get("securityRules"), sort_keys=True, default=str)
    meta_keys = ("name", "description", "pluralName", "titleExpression", "hasRecordEvents")
    metadata = {k: {"from": old.get(k), "to": new.get(k)} for k in meta_keys if old.get(k) != new.get(k)}
    return {
        "fields": fields, "relationships": relationships, "list_columns": list_columns, "source": source,
        "security_changed": security_changed, "metadata": metadata,
    }


NON_FIELD_RECORD_CHANGE = "non-field record type change (views, actions, filters or security)"


def summarize_record_type(
    uuid: str, name: str | None, old: Definition | None, new: Definition,
    inventory: Mapping[str, Mapping[str, Any]],
) -> ChangeSummary:
    f_new = _rt_fields(new.data)
    labels = {u: f.get("displayName") or f.get("fieldName") for u, f in f_new.items()}
    summary = ChangeSummary(
        uuid=uuid, name=name, type="RECORD_TYPE", is_new=old is None,
        version_range={"from": old.token if old else None, "to": new.token},
    )
    # What the record type can be called in a ticket: every field name and label.
    summary.details["vocabulary"] = _cap(
        [str(f.get("fieldName") or "") for f in f_new.values()] + [str(f.get("displayName") or "") for f in f_new.values()]
    )
    parts: list[str] = []
    if old is None:
        fields = list(f_new.values())[:PREVIEW_ITEMS]
        rels = list(_rt_relationships(new.data).values())[:PREVIEW_ITEMS]
        summary.added_terms = _cap(
            [str(name or ""), str(new.data.get("description") or ""), str(new.data.get("pluralName") or "")]
            + [str(f.get("fieldName") or "") for f in fields] + [str(f.get("displayName") or "") for f in fields]
            + [str(r.get("relationshipName") or "") for r in rels]
        )
        summary.details["preview"] = {"fields": [f.get("fieldName") for f in fields],
                                      "relationships": [r.get("relationshipName") for r in rels]}
        parts.append(f"new record type with {len(f_new)} field(s): " + _quote_list([str(f.get("fieldName")) for f in fields]))
        summary.summary_text = "; ".join(parts)
        return summary

    delta = diff_record_type(old.data, new.data)
    summary.details.update(delta)
    fields, rels = delta["fields"], delta["relationships"]
    added_terms: list[str] = []
    removed_terms: list[str] = []
    breaking: list[str] = []

    for f in fields["added"]:
        added_terms += [str(f["name"] or ""), str(f["label"] or "")]
        parts.append(f'added field "{f["name"]}"' + (f' ("{f["label"]}")' if f["label"] and f["label"] != f["name"] else ""))
    for f in fields["removed"]:
        removed_terms += [str(f["name"] or ""), str(f["label"] or "")]
        parts.append(f'removed field "{f["name"]}"')
        breaking.append(f'field "{f["name"]}" was removed')
    for f in fields["renamed"]:
        added_terms.append(str(f["to"] or ""))
        removed_terms.append(str(f["from"] or ""))
        parts.append(f'renamed field "{f["from"]}" to "{f["to"]}" (references are bound by id, so this is not breaking)')
    for f in fields["type_changed"]:
        parts.append(f'field "{f["name"]}" changed type ({f["from"]} to {f["to"]})')
        breaking.append(f'field "{f["name"]}" changed type ({f["from"]} to {f["to"]})')
    for f in fields["label_changed"]:
        added_terms.append(str(f["to"] or ""))
        removed_terms.append(str(f["from"] or ""))
        parts.append(f'changed label "{f["from"]}" to "{f["to"]}"')
    for r in rels["added"]:
        added_terms.append(str(r["name"] or ""))
        parts.append(f'added relationship "{r["name"]}"')
    for r in rels["removed"]:
        removed_terms.append(str(r["name"] or ""))
        parts.append(f'removed relationship "{r["name"]}"')
        breaking.append(f'relationship "{r["name"]}" was removed')
    for r in rels["changed"]:
        added_terms.append(str(r["to"] or ""))
        removed_terms.append(str(r["from"] or ""))
        parts.append(f'changed relationship "{r["from"]}"')
    if not rels.get("compared", True):
        summary.details["relationships_note"] = (
            "relationships not compared: the Dev MCP does not return them for past record type versions")
    cols = delta["list_columns"]
    if cols["added"] or cols["removed"]:
        added_terms += [str(labels.get(c) or "") for c in cols["added"]]
        parts.append(f"list columns changed (+{len(cols['added'])} -{len(cols['removed'])})")
    if delta["source"]:
        parts.append("source changed (" + ", ".join(delta["source"]) + ")")
        summary.review_reasons.append("record type source changed; the data model may need DB scripts")
    if delta["security_changed"]:
        parts.append("security rules changed")
        summary.review_reasons.append("record type security rules changed")
    for key, change in delta["metadata"].items():
        if key in ("name", "description", "pluralName") and isinstance(change["to"], str):
            added_terms.append(change["to"])
            if isinstance(change["from"], str):
                removed_terms.append(change["from"])
        parts.append(f"{key} changed" + (' (object renames are not breaking)' if key == "name" else ""))

    explained = bool(parts)
    if not explained:
        parts.append(NON_FIELD_RECORD_CHANGE)
        summary.review_reasons.append(NON_FIELD_RECORD_CHANGE)
    summary.details["non_field_change"] = not explained
    summary.added_terms = _cap(added_terms)
    summary.removed_terms = _cap(removed_terms)
    summary.breaking_reasons = breaking
    summary.is_breaking = bool(breaking)
    summary.summary_text = "; ".join(parts)
    return summary


# --------------------------------------------------------------------------- #
# Process model
# --------------------------------------------------------------------------- #
def _node_expressions(node: Mapping[str, Any]) -> list[str]:
    """Every SAIL expression a node holds, in a stable order."""
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    out: list[str] = []
    for key in ("inputs", "customInputs", "outputs", "customOutputs"):
        for item in data.get(key) or []:
            if isinstance(item, dict):
                for field_name in ("expression", "value"):
                    value = item.get(field_name)
                    if isinstance(value, str) and value.strip():
                        out.append(value)
    return out


def _node_fingerprint(node: Mapping[str, Any]) -> str:
    data = node.get("data") if isinstance(node.get("data"), dict) else {}
    return json.dumps({"type": node.get("type"), "data": data}, sort_keys=True, default=str)


def is_plugin_node(node_type: Any) -> bool:
    """A smart service that comes from a plug-in (`com.vendor.plugin.service`), not the platform."""
    text = str(node_type or "")
    return "." in text and not _BUILTIN_NODE_RE.match(text) and not text.startswith(("core.", "internal."))


def summarize_process_model(
    uuid: str, name: str | None, old: Definition | None, new: Definition,
    inventory: Mapping[str, Mapping[str, Any]],
) -> ChangeSummary:
    """Process variables, and nodes by uuid (type, name, inputs)."""
    summary = ChangeSummary(
        uuid=uuid, name=name, type="PROCESS_MODEL", is_new=old is None,
        version_range={"from": old.token if old else None, "to": new.token},
    )
    nodes_new = {str(n["uuid"]): n for n in new.data.get("nodes") or [] if isinstance(n, dict) and n.get("uuid")}
    vars_new = {str(v["name"]): v for v in new.data.get("processVariables") or [] if isinstance(v, dict) and v.get("name")}
    all_new_exprs = [e for n in nodes_new.values() for e in _node_expressions(n)]
    all_new_exprs += [str(v["value"]) for v in vars_new.values() if isinstance(v.get("value"), str)]
    refs: list[dict[str, Any]] = []
    for expr in all_new_exprs:
        refs += extract_references(scan_sail(expr)[0])
    seen: set[tuple[str, str]] = set()
    unique_refs = []
    for r in refs:
        key = (r["kind"], (r["uuid"] or r["name"]).casefold())
        if key not in seen:
            seen.add(key)
            unique_refs.append(r)
    summary.referenced_identifiers = resolve_references(unique_refs, inventory)
    plugin_nodes = [{"uuid": u, "name": _loc(n.get("name")), "type": n.get("type")}
                    for u, n in nodes_new.items() if is_plugin_node(n.get("type"))]
    summary.details["plugin_nodes"] = plugin_nodes
    summary.details["vocabulary"] = _cap([_loc(n.get("name")) or "" for n in nodes_new.values()])

    parts: list[str] = []
    if old is None:
        shown = list(nodes_new.values())[:PREVIEW_ITEMS]
        lits = [lit for e in all_new_exprs for lit in _clean_literals(scan_sail(e)[1])]
        summary.added_terms = _cap(
            [str(name or ""), str(_loc(new.data.get("description")) or "")]
            + [_loc(n.get("name")) or "" for n in shown] + list(vars_new)[:PREVIEW_ITEMS] + lits[:PREVIEW_ITEMS]
        )
        summary.details["preview"] = {"nodes": [_loc(n.get("name")) for n in shown], "variables": list(vars_new)[:PREVIEW_ITEMS]}
        parts.append(f"new process model with {len(nodes_new)} node(s) and {len(vars_new)} variable(s)")
        if plugin_nodes:
            summary.review_reasons.append("uses plug-in smart services; the target needs the plug-in")
        summary.summary_text = "; ".join(parts)
        return summary

    nodes_old = {str(n["uuid"]): n for n in old.data.get("nodes") or [] if isinstance(n, dict) and n.get("uuid")}
    vars_old = {str(v["name"]): v for v in old.data.get("processVariables") or [] if isinstance(v, dict) and v.get("name")}
    added_terms: list[str] = []
    removed_terms: list[str] = []
    lits_added: list[str] = []
    lits_removed: list[str] = []
    context_nodes: list[str] = []
    breaking: list[str] = []
    delta: dict[str, list[Any]] = {
        "variables_added": [], "variables_removed": [], "variables_changed": [],
        "nodes_added": [], "nodes_removed": [], "nodes_renamed": [], "nodes_changed": [],
    }

    for vname, v in vars_new.items():
        if vname not in vars_old:
            delta["variables_added"].append(vname)
            added_terms.append(vname)
            if v.get("isParameter") and v.get("isRequired"):
                breaking.append(f'new required parameter "{vname}"')
            continue
        before = vars_old[vname]
        changes = [k for k in ("type", "isParameter", "isRequired", "multiple") if before.get(k) != v.get(k)]
        if changes:
            delta["variables_changed"].append({"name": vname, "changed": changes})
            if v.get("isParameter") or before.get("isParameter"):
                if "type" in changes:
                    breaking.append(f'parameter "{vname}" changed type ({before.get("type")} to {v.get("type")})')
                elif "isRequired" in changes and v.get("isRequired"):
                    breaking.append(f'parameter "{vname}" became required')
                elif "isParameter" in changes and before.get("isParameter"):
                    breaking.append(f'"{vname}" is no longer a parameter')
    for vname, v in vars_old.items():
        if vname not in vars_new:
            delta["variables_removed"].append(vname)
            removed_terms.append(vname)
            if v.get("isParameter"):
                breaking.append(f'parameter "{vname}" was removed')

    for uuid_, n in nodes_new.items():
        node_name = _loc(n.get("name")) or ""
        if uuid_ not in nodes_old:
            delta["nodes_added"].append({"uuid": uuid_, "name": node_name, "type": n.get("type")})
            added_terms.append(node_name)
            node_lits = [lit for e in _node_expressions(n) for lit in _clean_literals(scan_sail(e)[1])]
            added_terms += node_lits
            lits_added += node_lits
            context_nodes.append(node_name)
            continue
        before = nodes_old[uuid_]
        before_name = _loc(before.get("name")) or ""
        if before_name != node_name:
            delta["nodes_renamed"].append({"uuid": uuid_, "from": before_name, "to": node_name})
            added_terms.append(node_name)
            removed_terms.append(before_name)
        if _node_fingerprint(before) != _node_fingerprint(n):
            old_lits = [lit for e in _node_expressions(before) for lit in _clean_literals(scan_sail(e)[1])]
            new_lits = [lit for e in _node_expressions(n) for lit in _clean_literals(scan_sail(e)[1])]
            a_lits, r_lits = multiset_diff(old_lits, new_lits)
            delta["nodes_changed"].append({"uuid": uuid_, "name": node_name, "type": n.get("type"),
                                           "type_changed": before.get("type") != n.get("type")})
            added_terms += a_lits
            removed_terms += r_lits
            lits_added += a_lits
            lits_removed += r_lits
            context_nodes.append(node_name)
    for uuid_, n in nodes_old.items():
        if uuid_ not in nodes_new:
            node_name = _loc(n.get("name")) or ""
            delta["nodes_removed"].append({"uuid": uuid_, "name": node_name, "type": n.get("type")})
            removed_terms.append(node_name)
            breaking.append(f'node "{node_name}" was removed')

    summary.details.update(delta)
    if delta["variables_added"]:
        parts.append("added variable " + _quote_list(delta["variables_added"]))
    if delta["variables_removed"]:
        parts.append("removed variable " + _quote_list(delta["variables_removed"]))
    for c in delta["variables_changed"]:
        parts.append(f'variable "{c["name"]}" changed ({", ".join(c["changed"])})')
    if delta["nodes_added"]:
        parts.append("added node " + _quote_list([n["name"] for n in delta["nodes_added"]]))
    if delta["nodes_removed"]:
        parts.append("removed node " + _quote_list([n["name"] for n in delta["nodes_removed"]]))
    for r in delta["nodes_renamed"]:
        parts.append(f'renamed node "{r["from"]}" to "{r["to"]}"')
    if delta["nodes_changed"]:
        parts.append("changed node " + _quote_list([n["name"] for n in delta["nodes_changed"]]))
    if not parts:
        parts.append("no readable change in variables or nodes")
    touched = {n["uuid"] for n in delta["nodes_added"] + delta["nodes_changed"]}
    if any(p["uuid"] in touched for p in plugin_nodes):
        summary.review_reasons.append("changes a plug-in smart service node; the target needs the plug-in")
    summary.added_terms = _cap(added_terms)
    summary.removed_terms = _cap(removed_terms)
    summary.added_literals = _cap(lits_added)
    summary.removed_literals = _cap(lits_removed)
    summary.context_terms = _cap(context_nodes)          # the nodes that changed say where the text lives
    summary.breaking_reasons = breaking
    summary.is_breaking = bool(breaking)
    summary.summary_text = "; ".join(parts)
    return summary


# --------------------------------------------------------------------------- #
# Constant, integration, web API (configuration)
# --------------------------------------------------------------------------- #
def diff_config(old: Mapping[str, Any], new: Mapping[str, Any]) -> dict[str, Any]:
    """Flattened differences between two definitions, ignoring bookkeeping keys."""
    def strip(d: Mapping[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in d.items() if k not in _IGNORED_KEYS and k != "expression"}

    a, b = flatten(strip(old)), flatten(strip(new))
    added = {k: b[k] for k in b if k not in a and b[k] not in (None, "", "[]")}
    removed = {k: a[k] for k in a if k not in b and a[k] not in (None, "", "[]")}
    changed = {k: {"from": a[k], "to": b[k]} for k in b if k in a and a[k] != b[k]}
    # null -> value and value -> null are really additions and removals.
    for k in [k for k, c in changed.items() if c["from"] in (None, "", "[]")]:
        added[k] = changed.pop(k)["to"]
    for k in [k for k, c in changed.items() if c["to"] in (None, "", "[]")]:
        removed[k] = changed.pop(k)["from"]
    return {"added": added, "removed": removed, "changed": changed}


def _terms_from_values(values: list[Any]) -> list[str]:
    return [v for v in (str(x) for x in values if isinstance(x, (str, int, float)) and not isinstance(x, bool))
            if v and re.search(r"[A-Za-z]", v)]


def summarize_constant(
    uuid: str, name: str | None, old: Definition | None, new: Definition,
) -> ChangeSummary:
    summary = ChangeSummary(
        uuid=uuid, name=name, type="CONSTANT", is_new=old is None,
        version_range={"from": old.token if old else None, "to": new.token},
    )
    if old is None:
        summary.added_terms = _cap([str(name or "")] + _terms_from_values([new.data.get("value")]))
        summary.summary_text = f'new {new.data.get("type")} constant'
        summary.details["preview"] = {"type": new.data.get("type"), "multiple": new.data.get("multiple")}
        return summary
    parts: list[str] = []
    for key in ("type", "multiple", "value", "name", "description"):
        if old.data.get(key) != new.data.get(key):
            summary.details.setdefault("changed", []).append(key)
    changed = summary.details.get("changed", [])
    if "type" in changed or "multiple" in changed:
        what = "type" if "type" in changed else "multiplicity"
        parts.append(f"changed {what} ({old.data.get('type')} to {new.data.get('type')})")
        summary.breaking_reasons.append(f"constant {what} changed")
    if "value" in changed:
        parts.append("changed value")
        summary.added_terms = _cap(_terms_from_values([new.data.get("value")]))
        summary.removed_terms = _cap(_terms_from_values([old.data.get("value")]))
        summary.added_literals = list(summary.added_terms)
        summary.removed_literals = list(summary.removed_terms)
        summary.review_reasons.append("constant value changed; it may differ per environment (import customization file)")
    if "name" in changed:
        parts.append("renamed (object renames are not breaking)")
    if "description" in changed:
        parts.append("changed description")
    summary.is_breaking = bool(summary.breaking_reasons)
    summary.summary_text = "; ".join(parts) or "no readable change in the definition"
    return summary


def summarize_configuration(
    obj_type: str, uuid: str, name: str | None, old: Definition | None, new: Definition,
    inventory: Mapping[str, Mapping[str, Any]],
) -> ChangeSummary:
    """Integrations: properties and inputs. Output-shape changes go to review."""
    summary = ChangeSummary(
        uuid=uuid, name=name, type=obj_type, is_new=old is None,
        version_range={"from": old.token if old else None, "to": new.token},
    )
    expr_summary = None
    if obj_type == "WEB_API":
        expr_summary = summarize_expression_object(obj_type, uuid, name, old, new, inventory)
        summary.referenced_identifiers = expr_summary.referenced_identifiers
    if old is None:
        props = flatten(new.data.get("properties") or {})
        summary.added_terms = _cap(
            [str(name or ""), str(new.data.get("description") or "")]
            + _terms_from_values(list(props.values())[:PREVIEW_ITEMS]) + list(_input_map(new.data))
            + (expr_summary.added_terms if expr_summary else [])
        )
        summary.details["preview"] = {"properties": list(props)[:PREVIEW_ITEMS]}
        summary.summary_text = f"new {obj_type.lower().replace('_', ' ')}"
        return summary

    delta = diff_config(old.data, new.data)
    summary.details["config"] = delta
    inputs = diff_inputs(old.data, new.data)
    summary.details["inputs"] = inputs
    parts: list[str] = []
    paths = list(delta["added"]) + list(delta["removed"]) + list(delta["changed"])
    for path in delta["added"]:
        parts.append(f"set {path}")
    for path in delta["removed"]:
        parts.append(f"cleared {path}")
    for path in delta["changed"]:
        parts.append(f"changed {path}")
    summary.added_terms = _cap(
        _terms_from_values(list(delta["added"].values()) + [c["to"] for c in delta["changed"].values()])
        + inputs["added"] + (expr_summary.added_terms if expr_summary else [])
    )
    summary.removed_terms = _cap(
        _terms_from_values(list(delta["removed"].values()) + [c["from"] for c in delta["changed"].values()])
        + inputs["removed"] + (expr_summary.removed_terms if expr_summary else [])
    )
    summary.added_literals = _cap(_terms_from_values(list(delta["added"].values()) + [c["to"] for c in delta["changed"].values()]))
    summary.removed_literals = _cap(_terms_from_values(list(delta["removed"].values()) + [c["from"] for c in delta["changed"].values()]))
    if expr_summary is not None:
        summary.added_literals = _cap(summary.added_literals + expr_summary.added_literals)
        summary.removed_literals = _cap(summary.removed_literals + expr_summary.removed_literals)
        summary.context_terms = list(expr_summary.context_terms)
    if inputs["added"]:
        parts.append("added input " + _quote_list(inputs["added"]))
    if inputs["removed"]:
        parts.append("removed input " + _quote_list(inputs["removed"]))
    summary.breaking_reasons = _input_breaking(inputs)
    summary.is_breaking = bool(summary.breaking_reasons)
    shape = [p for p in paths if _OUTPUT_SHAPE_RE.search(p)]
    if shape:
        summary.review_reasons.append(
            f"output handling changed ({', '.join(shape)}); callers may receive a different shape"
        )
    if expr_summary is not None:
        parts += [p for p in expr_summary.summary_text.split("; ") if p and p not in parts]
        summary.review_reasons += [r for r in expr_summary.review_reasons if r not in summary.review_reasons]
        summary.details["expression"] = {k: expr_summary.details.get(k) for k in ("lines_added", "lines_removed")}
    summary.summary_text = "; ".join(parts) or "no readable change in the definition"
    return summary


# --------------------------------------------------------------------------- #
# Reading definitions
# --------------------------------------------------------------------------- #
def read_expression_response(data: Mapping[str, Any]) -> str:
    """The expression body a getter produced.

    No `expressionFilePath` in the response means the body is empty: the getter
    writes no file for an empty body, so nothing is read, and a file that happens
    to exist at some path is never trusted. A response that names a file the
    server did not leave behind is an error, not an empty body.
    """
    inline = data.get("expression")
    if isinstance(inline, str):
        return inline
    named = data.get("expressionFilePath")
    if not named:
        return ""
    path = Path(str(named))
    if not path.is_file():
        raise DiffError(f"the getter reported {path.name} but the file was not written")
    return path.read_text(encoding="utf-8", errors="replace")


class DefinitionFetcher:
    """Reads definitions through the Dev MCP, one call at a time.

    Expression bodies go to files in `tmpdir`. Every call uses a fresh file name,
    and a file already at that name is deleted before the call.
    """

    def __init__(self, ctx: Any, tmpdir: Path):
        self.ctx = ctx
        self.tmpdir = Path(tmpdir)
        self._counter = itertools.count(1)
        self.cache: dict[tuple[str, str | None], Definition] = {}

    async def fetch(self, obj_type: str, uuid: str, version: str | None) -> Definition:
        key = (uuid, version)
        if key in self.cache:
            return self.cache[key]
        getter = GETTERS.get(obj_type)
        if getter is None:
            raise DiffError(f"no getter for {obj_type}")
        args: dict[str, Any] = {"uuid": uuid}
        if version:
            args["version"] = version
        path: Path | None = None
        if obj_type in EXPRESSION_GETTER_TYPES:
            self.tmpdir.mkdir(parents=True, exist_ok=True)
            path = self.tmpdir / f"expr-{next(self._counter)}.sail"
            path.unlink(missing_ok=True)
            args["expressionFilePath"] = str(path)
        data = await self.ctx.call_dict(getter, args)
        expression = read_expression_response(data) if path is not None else ""
        if path is not None:
            path.unlink(missing_ok=True)
        body = {k: v for k, v in data.items() if k not in ("expressionFilePath", "expression")}
        definition = Definition(data=body, expression=expression, token=version or str(data.get("versionId") or "") or None)
        self.cache[key] = definition
        return definition


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def summarize_definitions(
    obj_type: str, uuid: str, name: str | None, old: Definition | None, new: Definition,
    inventory: Mapping[str, Mapping[str, Any]],
) -> ChangeSummary:
    """Dispatch to the right diff for the type. Pure: no MCP calls."""
    if obj_type in ("INTERFACE", "EXPRESSION_RULE"):
        return summarize_expression_object(obj_type, uuid, name, old, new, inventory)
    if obj_type == "RECORD_TYPE":
        return summarize_record_type(uuid, name, old, new, inventory)
    if obj_type == "PROCESS_MODEL":
        return summarize_process_model(uuid, name, old, new, inventory)
    if obj_type == "CONSTANT":
        return summarize_constant(uuid, name, old, new)
    if obj_type in ("INTEGRATION", "WEB_API"):
        return summarize_configuration(obj_type, uuid, name, old, new, inventory)
    raise DiffError(f"no diff for {obj_type}")


async def summarize_versions(
    fetcher: DefinitionFetcher, *, obj_type: str, uuid: str, name: str | None,
    old_token: str | None, new_token: str | None, inventory: Mapping[str, Mapping[str, Any]],
) -> ChangeSummary:
    """Read the two versions and summarize the difference.

    A read that fails (including a plain-text answer) gives an `unavailable`
    summary, never an exception, so one unreadable object cannot hide the rest.
    """
    range_ = {"from": old_token, "to": new_token}
    try:
        new = await fetcher.fetch(obj_type, uuid, new_token)
        old = await fetcher.fetch(obj_type, uuid, old_token) if old_token else None
        summary = summarize_definitions(obj_type, uuid, name, old, new, inventory)
    except (McpToolError, DiffError) as exc:
        return unavailable_summary(uuid, name, obj_type, str(exc)[:300], version_range=range_)
    summary.version_range = {"from": old_token, "to": new_token or new.token}
    return summary


def full_references(
    obj_type: str, definition: "Definition", inventory: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Identifiers in the FULL definition (not a diff), with string literals and comments skipped.

    `recordType!` and its fields and relationships are bound by UUID. `cons!`, `rule!`
    and `type!` are known by name and resolved against the inventory (a name shared by
    several objects is `ambiguous`, never guessed). A record type's relationships point at
    other record types by UUID. Returns:

    * `references`: every identifier found, with `resolved_uuid` when it is in the inventory
    * `uuids`: the distinct inventory objects referenced
    * `unresolved`: identifiers that are not in this application's inventory
    * `plugin_nodes`: plug-in smart service nodes of a process model
    """
    expressions: list[str] = []
    extra: list[dict[str, Any]] = []
    plugins: list[dict[str, Any]] = []
    data = definition.data
    if obj_type in ("INTERFACE", "EXPRESSION_RULE", "WEB_API"):
        expressions.append(definition.expression)
    elif obj_type == "PROCESS_MODEL":
        for node in data.get("nodes") or []:
            if isinstance(node, dict):
                expressions += _node_expressions(node)
                if is_plugin_node(node.get("type")):
                    plugins.append({"uuid": node.get("uuid"), "name": _loc(node.get("name")), "type": node.get("type")})
        for var in data.get("processVariables") or []:
            if isinstance(var, dict) and isinstance(var.get("value"), str):
                expressions.append(var["value"])
    elif obj_type == "RECORD_TYPE":
        if isinstance(data.get("titleExpression"), str):
            expressions.append(data["titleExpression"])
        for rel in _rt_relationships(data).values():
            target = rel.get("targetRecordTypeUuid")
            if target:
                extra.append({"kind": "recordType", "uuid": str(target), "name": rel.get("relationshipName"), "ns": None})
    refs: list[dict[str, Any]] = list(extra)
    for expr in expressions:
        refs += extract_references(scan_sail(expr)[0])
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for r in refs:
        key = (r["kind"], str(r.get("uuid") or r["name"]).casefold())
        if key not in seen:
            seen.add(key)
            unique.append(r)
    resolved = resolve_references(unique, inventory)
    uuids = _uniq([r["resolved_uuid"] for r in resolved if r.get("resolved_uuid")])
    unresolved = [r for r in resolved if r["kind"] in ("recordType", "constant", "rule", "type") and not r.get("resolved")]
    return {"references": resolved, "uuids": uuids, "unresolved": unresolved, "plugin_nodes": plugins}


MAX_ATTRIBUTION_STEPS = 8        # more pending versions than this are summarised as one combined change


@dataclass
class SummaryRun:
    """One primary summary per pending object, plus the foreign changes.

    `summaries` is what the matcher reads: the "mine" summary when the object has
    saves attributed to this ticket, else the foreign one, else (no attribution) the
    combined change with scope "all". `foreign` holds the other developers' changes
    to an object that also has changes of this ticket's. `basis` says how each
    object was summarised.
    """

    summaries: list[ChangeSummary] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    foreign: list[ChangeSummary] = field(default_factory=list)
    basis: dict[str, str] = field(default_factory=dict)
    fetcher: Any = None          # the DefinitionFetcher, so later stages reuse its cache (not serialised)

    def by_uuid(self) -> dict[str, ChangeSummary]:
        return {s.uuid: s for s in self.summaries}

    def foreign_by_uuid(self) -> dict[str, ChangeSummary]:
        return {s.uuid: s for s in self.foreign}

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": len(self.summaries),
            "summaries": [s.to_dict() for s in self.summaries],
            "foreign": [s.to_dict() for s in self.foreign],
            "basis": self.basis,
            "skipped": self.skipped,
        }


def merge_summaries(steps: list[ChangeSummary], scope: str) -> ChangeSummary | None:
    """Combine step summaries (oldest first) of one object into one."""
    if not steps:
        return None
    first, last = steps[0], steps[-1]
    merged = ChangeSummary(
        uuid=last.uuid, name=last.name, type=last.type, scope=scope,
        status="unavailable" if any(s.status == "unavailable" for s in steps) else "ok",
        is_new=first.is_new, is_breaking=any(s.is_breaking for s in steps),
        version_range={"from": first.version_range.get("from"), "to": last.version_range.get("to")},
        referenced_identifiers=last.referenced_identifiers,
    )
    for attr in ("added_terms", "removed_terms", "added_literals", "removed_literals", "context_terms",
                 "breaking_reasons", "review_reasons"):
        setattr(merged, attr, _uniq([item for s in steps for item in getattr(s, attr)]))
    merged.summary_text = "; ".join(_uniq([s.summary_text for s in steps if s.summary_text]))
    merged.details = dict(last.details)
    merged.details["steps"] = [dict(s.version_range) for s in steps]
    return merged


async def summarize_changes(
    ctx: Any,
    pending: Any,
    attribution: Any,
    inventory: Mapping[str, Mapping[str, Any]],
    *,
    tmpdir: Path,
    max_objects: int = 25,
    mine_class: str = "mine",
) -> SummaryRun:
    """A ChangeSummary for every pending object (up to `max_objects`), sequentially.

    `pending` is a `picker_evidence.PendingResult`, `attribution` an
    `AttributionResult` or None. The new version is the newest one attributed to
    the ticket, else the newest pending one; the old version is the one just
    before the first pending version (`previous_token`).
    """
    fetcher = DefinitionFetcher(ctx, tmpdir)
    run = SummaryRun(fetcher=fetcher)
    attributed = attribution.by_uuid() if attribution is not None else {}
    for index, obj in enumerate(pending.objects):
        if index >= max_objects:
            run.skipped.append({"uuid": obj.uuid, "name": obj.name, "reason": f"over the {max_objects} object limit"})
            continue
        if obj.source == "cdt":
            run.summaries.append(_cdt_summary(obj))
            continue
        if obj.source == "no_history" or obj.type not in GETTERS:
            reason = "no version history" if obj.source == "no_history" else f"no diff support for {obj.type}"
            run.summaries.append(unavailable_summary(
                obj.uuid, obj.name, obj.type, reason,
                review=f"{obj.type} changed; {reason}, so the change cannot be described",
            ))
            continue
        classes = {v.token: v.klass for v in (attributed[obj.uuid].versions if obj.uuid in attributed else []) if v.token}
        tokens = sorted((v.token for v in obj.pending if v.token and not v.is_draft), key=_token_order)   # oldest first
        classified = any(classes.get(t) not in (None, "unknown") for t in tokens)

        async def read(old: str | None, new: str | None) -> ChangeSummary:
            return await summarize_versions(
                fetcher, obj_type=obj.type, uuid=obj.uuid, name=obj.name,
                old_token=old, new_token=new, inventory=inventory)

        if obj.never_published:
            # The draft is what ships. Nobody can say whose saves it holds.
            summary = await read(None, None)
            summary.scope = "all"
            summary.review_reasons.append("process model was never published; the unpublished draft is what would ship")
            summary.details["attribution"] = "unavailable: the model was never published"
            run.summaries.append(summary)
            run.basis[obj.uuid] = "draft_only"
        elif obj.previous_token is None and tokens:
            # New to the target: the whole object ships, so describe the whole object.
            mine_tokens = [t for t in tokens if classes.get(t) == mine_class]
            new_token = mine_tokens[-1] if mine_tokens else tokens[-1]
            summary = await read(None, new_token)
            if mine_tokens or not classified:
                summary.scope = "mine" if mine_tokens else "all"
            else:
                summary.scope = "foreign"
            summary.details["attribution"] = (
                "new object; described from its newest version" + ("" if classified else " (attribution unavailable)"))
            run.summaries.append(summary)
            run.basis[obj.uuid] = "new_object" if classified else "new_object_no_attribution"
        elif classified and 1 <= len(tokens) <= MAX_ATTRIBUTION_STEPS:
            chain = [obj.previous_token] + tokens
            mine_steps: list[ChangeSummary] = []
            other_steps: list[ChangeSummary] = []
            for old, new in zip(chain, chain[1:]):
                step = await read(old, new)
                (mine_steps if classes.get(new) == mine_class else other_steps).append(step)
            mine = merge_summaries(mine_steps, "mine")
            other = merge_summaries(other_steps, "foreign")
            if mine is not None:
                run.summaries.append(mine)
                if other is not None:
                    run.foreign.append(other)
            else:
                run.summaries.append(other)          # nothing of this ticket's: the foreign change is all there is
            run.basis[obj.uuid] = "attributed"
        else:
            new_token = tokens[-1] if tokens else obj.ledger_token
            summary = await read(obj.previous_token, new_token)
            summary.scope = "all"
            why = ("attribution unavailable" if not classified else f"more than {MAX_ATTRIBUTION_STEPS} pending versions")
            summary.details["attribution"] = f"unavailable: all pending versions combined ({why})"
            run.summaries.append(summary)
            run.basis[obj.uuid] = "all_pending_no_attribution"
    return run


def _token_order(token: str) -> tuple[int, ...]:
    """Sort key for a version token ("6", "4.0"); an unreadable token sorts first."""
    try:
        return tuple(int(p) for p in str(token).split("."))
    except ValueError:
        return (-1,)


def _cdt_summary(obj: Any) -> ChangeSummary:
    changed = obj.pending[0].saved_on if obj.pending else None
    stamp = changed.isoformat() if changed else "unknown"
    return ChangeSummary(
        uuid=obj.uuid, name=obj.name, type="DATA_TYPE", status="ok", is_breaking=True,
        version_range={"from": obj.shipped_token, "to": obj.ledger_token},
        summary_text=f"custom data type changed; details unavailable (lastModifiedAt {stamp})",
        breaking_reasons=["custom data type changed: field renames and removals are treated as breaking until verified"],
        review_reasons=["custom data type changed; it may need DB scripts"],
        details={"unavailable": "custom data types keep no version history", "last_modified_at": stamp},
    )
