"""Deterministic intent matcher (object picking v2.1, Phase 3, SHADOW MODE).

Scores how well the ticket text explains each candidate object. It reads the
ticket words and, for each object, a vocabulary built from:

  * the change summary (terms added or removed in the pending versions)  weight 3.0
  * record type field names and labels, process model node names          weight 1.5
  * the object name                                                       weight 1.0
  * the object description                                                weight 0.75

Everything is plain string work: lower-casing, singularizing, a 4-character
prefix stem and a synonym file. There is no model call, so a result can always
be explained by the words that produced it (`matched_terms`, `evidence_strings`).

Nothing here changes which objects get picked. Phase 4 decides how to use it.
"""

from __future__ import annotations

import logging
import math
import os
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

log = logging.getLogger("appian-webhook.intent")

DEFAULT_SYNONYMS_FILE = Path(__file__).resolve().parent / "picker_synonyms.yaml"

WEIGHT_CHANGE = 3.0           # a term the change added or removed (a field name, an input...)
WEIGHT_LITERAL = 3.0          # a text value the change added or removed (whole words only)
WEIGHT_QUOTED = 4.0           # the whole added or removed text appears in the ticket
WEIGHT_FIELD = 1.5
WEIGHT_CONTEXT = 1.0          # the component and parameter that hold a changed text ("text field", "label")
WEIGHT_NAME = 1.0             # all of a name's distinctive words; a share of it for a partial name
WEIGHT_DESCRIPTION = 0.75
WEIGHT_NAMED = 3.0            # the ticket names the object in full
WEIGHT_FOREIGN_FACTOR = 0.5   # evidence from someone else's change counts for half
SCORE_SCALE = 3.0             # text_score = 1 - exp(-raw / SCORE_SCALE)
STEM_LENGTH = 4
MAX_UNCHANGED_CANDIDATES = 15

KIND_WEIGHTS = {
    "literal": WEIGHT_LITERAL, "change": WEIGHT_CHANGE, "field": WEIGHT_FIELD, "context": WEIGHT_CONTEXT,
    "description": WEIGHT_DESCRIPTION,
}
KIND_LABELS = {
    "literal": "text value",
    "change": "changed term",
    "field": "field, label or node name",
    "context": "where the text sits",
    "description": "object description",
}
# Whose change a piece of evidence comes from, as shown in the evidence strings.
SOURCE_LABELS = {
    "mine": "changed in this work",
    "foreign": "foreign change",
    "all": "pending change, attribution unavailable",
}

# Words that carry no object meaning: grammar, and the verbs every ticket uses.
STOPWORDS = frozenset("""
a an and are as at be been but by can could did do does for from had has have how i if in into is it its
may me my not of on or our out so than that the their them then there these they this to up us was we were
what when where which who will with would you your
add adds added adding update updates updated updating change changes changed changing fix fixes fixed
new make made makes create created creates remove removed removes delete deleted modify modified
need needs needed want wants should must please also now just still more some any all
ticket story task bug appian app application user users
show shows showed display displays displayed set sets get gets use uses used using allow allows
field fields column columns object objects type types
""".split())

# Words in an object NAME that only say what kind of object it is. They are no
# evidence that a ticket means this object ("PT_interface1" is not named by "interface").
NAME_GENERIC_WORDS = frozenset("""
interface rule constant record process model integration api web site portal data store
expression folder group test
""".split())


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class IntentConfig:
    text_threshold: float = 0.5
    strong_threshold: float = 0.7
    synonyms_file: Path = DEFAULT_SYNONYMS_FILE

    @classmethod
    def from_env(cls) -> "IntentConfig":
        def num(name: str, default: float) -> float:
            try:
                return float(os.getenv(name, "") or default)
            except ValueError:
                return default

        configured = os.getenv("PICKER_SYNONYMS_FILE")
        return cls(
            text_threshold=num("TEXT_MATCH_THRESHOLD", 0.5),
            strong_threshold=num("TEXT_MATCH_STRONG_THRESHOLD", 0.7),
            synonyms_file=Path(configured) if configured else DEFAULT_SYNONYMS_FILE,
        )


# --------------------------------------------------------------------------- #
# Text normalisation
# --------------------------------------------------------------------------- #
_WORD_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+|\d+")


def singularize(word: str) -> str:
    if len(word) > 4 and word.endswith("ies"):
        return word[:-3] + "y"
    if len(word) > 4 and word.endswith("sses"):
        return word[:-2]
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    return word


def stem(word: str) -> str:
    """4-character prefix: 'regions', 'regional' and 'region' all become 'regi'."""
    return word[:STEM_LENGTH]


def split_words(text: str) -> list[str]:
    """Lower-cased words. Splits camelCase, snake_case and punctuation."""
    return [m.group(0).lower() for m in _WORD_RE.finditer(text or "")]


def tokenize(text: str) -> list[tuple[str, str]]:
    """(display word, stem) pairs for the meaningful words, in order."""
    out: list[tuple[str, str]] = []
    for word in split_words(text):
        word = singularize(word)
        if word in STOPWORDS or len(word) < 2:
            continue
        out.append((word, stem(word)))
    return out


# --------------------------------------------------------------------------- #
# Synonyms
# --------------------------------------------------------------------------- #
def parse_simple_yaml(text: str) -> dict[str, Any]:
    """Parse the small subset of YAML the synonym file uses.

    `groups:` holds `- [a, b, c]` lines (or `- a, b, c`); `phrases:` holds
    `key: value` lines. Comments start with `#`. Used only when PyYAML is not
    installed.
    """
    data: dict[str, Any] = {"groups": [], "phrases": {}}
    section: str | None = None
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line.startswith((" ", "\t", "-")) and line.rstrip().endswith(":"):
            section = line.strip()[:-1]
            continue
        body = line.strip()
        if section == "groups" and body.startswith("-"):
            items = body[1:].strip().strip("[]")
            words = [w.strip().strip("'\"") for w in items.split(",")]
            data["groups"].append([w for w in words if w])
        elif section == "phrases" and ":" in body:
            key, _, value = body.partition(":")
            data["phrases"][key.strip().strip("'\"")] = value.strip().strip("'\"")
    return data


@dataclass
class Synonyms:
    groups: list[list[str]] = field(default_factory=list)
    phrases: dict[str, str] = field(default_factory=dict)
    source: str = "none"
    _canon: dict[str, str] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        self._canon = {}
        for index, group in enumerate(self.groups):
            for word in group:
                for w in split_words(str(word)):
                    self._canon.setdefault(stem(singularize(w)), f"~{index}")
        self.phrases = {str(k).lower(): str(v).lower() for k, v in self.phrases.items()}

    def apply_phrases(self, text: str) -> str:
        # Case is kept: camelCase names ("ProjectList") are split on it later.
        out = text or ""
        for phrase, replacement in self.phrases.items():
            out = re.sub(rf"\b{re.escape(phrase)}\b", replacement, out, flags=re.IGNORECASE)
        return out

    def key(self, word_stem: str) -> str:
        """The key two synonyms share: their group, else their own stem."""
        return self._canon.get(word_stem, word_stem)

    def group_words(self, key: str) -> list[str]:
        if not key.startswith("~"):
            return []
        return self.groups[int(key[1:])]


def load_synonyms(path: Path | str | None) -> Synonyms:
    """Read the synonym file. A missing or unreadable file gives no synonyms, never an error."""
    if not path:
        return Synonyms(source="none")
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError as exc:
        log.warning("synonym file %s not readable: %s", p, exc)
        return Synonyms(source=f"unreadable: {p.name}")
    data: dict[str, Any] | None = None
    try:
        import yaml  # type: ignore[import-untyped]

        loaded = yaml.safe_load(text)
        data = loaded if isinstance(loaded, dict) else {}
    except ImportError:
        data = parse_simple_yaml(text)
    except Exception as exc:  # noqa: BLE001 - a bad file must not stop a run
        log.warning("synonym file %s is not valid YAML (%s); using the built-in parser", p, exc)
        data = parse_simple_yaml(text)
    groups = [[str(w) for w in g] for g in (data.get("groups") or []) if isinstance(g, (list, tuple))]
    phrases = data.get("phrases") if isinstance(data.get("phrases"), dict) else {}
    return Synonyms(groups=groups, phrases=phrases, source=p.name)


# --------------------------------------------------------------------------- #
# Vocabulary
# --------------------------------------------------------------------------- #
@dataclass
class VocabEntry:
    kind: str       # literal | change | field | context | description
    term: str       # the original term it came from, for the explanation
    source: str = "mine"      # whose change: mine | foreign | all ("" for a description)
    exact: bool = False       # text values match exact words only, never a synonym

    @property
    def weight(self) -> float:
        base = KIND_WEIGHTS[self.kind]
        return base * WEIGHT_FOREIGN_FACTOR if self.source == "foreign" else base


def _is_noise(word: str, st: str, common: set[str]) -> bool:
    """Words that are no evidence: the app prefix, the kind of object, grammar and generic verbs."""
    return st in common or word in NAME_GENERIC_WORDS or word in STOPWORDS


def _put(vocab: dict[str, VocabEntry], key: str, entry: VocabEntry) -> None:
    current = vocab.get(key)
    rank = (entry.source != "foreign", entry.weight)
    if current is None or rank > (current.source != "foreign", current.weight):
        vocab[key] = entry


def _add_terms(
    vocab: dict[str, VocabEntry], text: Any, kind: str, source: str, syn: Synonyms, common: set[str],
    *, exact: bool = False,
) -> None:
    """Add the words of `text`. Prefix and noise words are dropped. A text value (`exact`)
    is keyed by its plain words; everything else by stem and synonym group."""
    if not isinstance(text, str) or not text.strip():
        return
    pairs = [(singularize(w), None) for w in split_words(text)] if exact else tokenize(syn.apply_phrases(text))
    for word, st in pairs:
        if exact:
            st = stem(word)
            if len(word) < 2:
                continue
        if _is_noise(word, st, common):
            continue
        key = f"={word}" if exact else syn.key(st)
        _put(vocab, key, VocabEntry(kind, text.strip(), source, exact))


def norm_phrase(text: str) -> list[str]:
    """Lower-case alphanumeric words, with nothing dropped: how a quoted text is compared."""
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _phrase_ok(tokens: list[str]) -> bool:
    return bool(tokens) and len("".join(tokens)) >= 2 and any(t not in STOPWORDS for t in tokens)


def build_vocabulary(
    obj: Mapping[str, Any], summaries: Any, description: str | None, syn: Synonyms, common: set[str],
) -> dict[str, VocabEntry]:
    """Words a ticket can match for one object, by weight: text values and changed terms
    (3.0), field and node names (1.5), where the text sits (1.0), the description (0.75).

    `summaries` is one change summary or a list of them; each is read as its own
    `scope` ("mine", "foreign" or "all"). An object's name is not here: it is scored by
    how much of it the ticket covers (`name_coverage`).
    """
    vocab: dict[str, VocabEntry] = {}
    if summaries is not None and not isinstance(summaries, (list, tuple)):
        summaries = [summaries]
    for s in summaries or []:
        source = getattr(s, "scope", "mine")
        added_lits = list(getattr(s, "added_literals", []) or [])
        removed_lits = list(getattr(s, "removed_literals", []) or [])
        literals = set(added_lits) | set(removed_lits)
        for text in added_lits + removed_lits:
            _add_terms(vocab, text, "literal", source, syn, common, exact=True)
        for term in list(getattr(s, "added_terms", []) or []) + list(getattr(s, "removed_terms", []) or []):
            if term not in literals:
                _add_terms(vocab, term, "change", source, syn, common)
        for term in getattr(s, "context_terms", []) or []:
            _add_terms(vocab, term, "context", source, syn, common)
        if source != "foreign":
            for term in (getattr(s, "details", {}) or {}).get("vocabulary") or []:
                _add_terms(vocab, term, "field", source, syn, common)
    _add_terms(vocab, description, "description", "", syn, common)
    return vocab


def common_name_stems(inventory: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """Stems in so many object names that they say nothing ('PT' in every PT_ object)."""
    names = [str(m.get("name") or "") for m in inventory.values() if m.get("name")]
    if len(names) < 6:
        return set()
    counts: Counter[str] = Counter()
    for name in names:
        counts.update({stem(singularize(w)) for w in split_words(name)})
    limit = max(5, int(len(names) * 0.3))
    return {st for st, n in counts.items() if n >= limit}


def distinctive_name_words(name: Any, common: set[str]) -> tuple[list[str], bool]:
    """The words that identify an object by name: `(words, nameable_by_part)`.

    The app prefix is left out. So are bare digits and words that only say what kind
    of object it is, unless nothing else is left. Meaningful verbs stay: "create" is
    part of "PT Create Project". A name with nothing distinctive ("PT_interface1")
    can only be named in full, so `nameable_by_part` is False.
    """
    words = [singularize(w) for w in split_words(str(name or ""))]
    words = [w for w in words if stem(w) not in common]
    core = [w for w in words if not w.isdigit() and w not in NAME_GENERIC_WORDS]
    if core:
        return core, True
    return words, False


def name_coverage(
    name: Any, ticket_words: set[str], ticket_keys: set[str], syn: Synonyms, common: set[str],
) -> tuple[float, list[str], list[str]]:
    """How much of the name's distinctive words the ticket contains: `(share, matched, words)`."""
    words, by_part = distinctive_name_words(name, common)
    if not words:
        return 0.0, [], []
    matched = [w for w in words if w in ticket_words or syn.key(stem(w)) in ticket_keys]
    share = len(matched) / len(words)
    if not by_part and share < 1.0:
        return 0.0, [], words          # a name of kind words and digits counts only when all of it is there
    return share, matched, words


def _contains_sequence(haystack: list[str], needle: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    return any(haystack[i:i + len(needle)] == needle for i in range(len(haystack) - len(needle) + 1))


# --------------------------------------------------------------------------- #
# Matching
# --------------------------------------------------------------------------- #
@dataclass
class IntentCandidate:
    uuid: str
    name: str | None
    type: str | None
    pending: bool
    text_score: float
    matched: bool
    strong: bool
    has_change_evidence: bool          # a match on a change made in this work (not a foreign one)
    named_in_ticket: bool              # the full distinctive name is in the ticket
    matched_terms: list[str]
    evidence_strings: list[str]
    eligible: bool = False             # pending, matches, and the match is on this work's change
    eligible_reason: str = ""
    evidence_basis: str = "none"       # mine | all | foreign_only | none
    name_coverage: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return dict(self.__dict__)


@dataclass
class IntentResult:
    ticket_terms: list[str]
    candidates: list[IntentCandidate]
    text_threshold: float
    strong_threshold: float
    synonyms_source: str

    def by_uuid(self) -> dict[str, IntentCandidate]:
        return {c.uuid: c for c in self.candidates}

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_terms": self.ticket_terms,
            "text_threshold": self.text_threshold,
            "strong_threshold": self.strong_threshold,
            "synonyms": self.synonyms_source,
            "candidates": [c.to_dict() for c in self.candidates],
        }


def match_intent(
    ticket_text: str,
    pending: Iterable[Any],
    inventory: Mapping[str, Mapping[str, Any]],
    *,
    summaries: Mapping[str, Any] | None = None,
    foreign_summaries: Mapping[str, Any] | None = None,
    descriptions: Mapping[str, str] | None = None,
    config: IntentConfig | None = None,
    synonyms: Synonyms | None = None,
) -> IntentResult:
    """Score each pending object, and any other inventory object the ticket names.

    `pending` holds objects with `uuid`, `name`, `type` (a `PendingObject`).
    `summaries` are the primary change summaries (each carries its `scope`) and
    `foreign_summaries` the other developers' changes to the same objects.

    * Text values (added or removed literals) match whole words only, or as a whole
      phrase (a "quoted text match"). Synonyms never apply to them.
    * Synonyms apply to names, descriptions, field names, changed terms and context terms.
    * An object that is not pending is scored on name and description only. It is never
      strong and never eligible: it is "named but unchanged".
    * Evidence from a foreign change counts for less and never makes an object strong
      or eligible.
    """
    cfg = config or IntentConfig.from_env()
    syn = synonyms if synonyms is not None else load_synonyms(cfg.synonyms_file)
    summaries = summaries or {}
    foreign_summaries = foreign_summaries or {}
    descriptions = descriptions or {}

    text = syn.apply_phrases(ticket_text)
    ticket_pairs = tokenize(text)
    ticket_words = {singularize(w) for w in split_words(text)}
    ticket_keys: dict[str, str] = {}                       # synonym/stem key -> a ticket word
    for word, st in ticket_pairs:
        ticket_keys.setdefault(syn.key(st), word)
    ticket_stem_keys = {syn.key(stem(w)) for w in ticket_words}
    ticket_norm = norm_phrase(ticket_text)
    common = common_name_stems(inventory)

    def score(uuid: str, obj: Mapping[str, Any], *, is_pending: bool) -> IntentCandidate:
        mine_like = summaries.get(uuid) if is_pending else None
        others = foreign_summaries.get(uuid) if is_pending else None
        sums = [s for s in (mine_like, others) if s is not None]
        vocab = build_vocabulary(obj, sums, descriptions.get(uuid), syn, common)
        raw = 0.0
        matched_terms: list[str] = []
        evidence: list[str] = []
        mine_hit = foreign_hit = False
        basis_label = "mine"

        def note(term: str) -> None:
            if term not in matched_terms:
                matched_terms.append(term)

        # words: text values by exact word, everything else by stem and synonym group
        for word in sorted(ticket_words):
            entry = vocab.get(f"={word}")
            if entry is not None:
                raw += entry.weight
                note(word)
                evidence.append(f'ticket word "{word}" is in the {KIND_LABELS[entry.kind]} "{entry.term}" '
                                f'[{SOURCE_LABELS[entry.source]}]')
                if entry.source == "foreign":
                    foreign_hit = True
                else:
                    mine_hit = True
                    basis_label = entry.source
        for key, ticket_word in ticket_keys.items():
            entry = vocab.get(key)
            if entry is None:
                continue
            raw += entry.weight
            note(ticket_word)
            via = " (synonym)" if key.startswith("~") and ticket_word not in split_words(entry.term) else ""
            tag = f"[{SOURCE_LABELS[entry.source]}]" if entry.source else "[object description]"
            evidence.append(f'ticket word "{ticket_word}" matches {KIND_LABELS[entry.kind]} "{entry.term}" {tag}{via}')
            # A context term (where the text sits) scores a little but is not evidence of the change.
            if entry.kind == "change" and entry.source:
                if entry.source == "foreign":
                    foreign_hit = True
                else:
                    mine_hit = True
                    basis_label = entry.source
        # quoted text: a whole added or removed text value appears in the ticket
        for s in sums:
            for literal in list(getattr(s, "added_literals", []) or []) + list(getattr(s, "removed_literals", []) or []):
                tokens = norm_phrase(literal)
                if _phrase_ok(tokens) and _contains_sequence(ticket_norm, tokens):
                    factor = WEIGHT_FOREIGN_FACTOR if s.scope == "foreign" else 1.0
                    raw += WEIGHT_QUOTED * factor
                    note(literal)
                    evidence.append(f'quoted text match: "{literal}" appears in the ticket [{SOURCE_LABELS[s.scope]}]')
                    if s.scope == "foreign":
                        foreign_hit = True
                    else:
                        mine_hit = True
                        basis_label = s.scope
        # the object's own name, by how much of it the ticket covers
        share, matched_name_words, name_words = name_coverage(
            obj.get("name"), ticket_words, ticket_stem_keys, syn, common)
        named = bool(name_words) and share == 1.0 and bool(matched_name_words)
        if share > 0:
            raw += WEIGHT_NAME * share
            for w in matched_name_words:
                note(w)
            if named:
                raw += WEIGHT_NAMED
                evidence.append(f'ticket names "{obj.get("name")}" outright')
            else:
                evidence.append(
                    f'ticket covers {len(matched_name_words)} of {len(name_words)} distinctive words of '
                    f'"{obj.get("name")}" ({", ".join(matched_name_words)}): a partial name')

        text_score = round(1 - math.exp(-raw / SCORE_SCALE), 4)
        matched = text_score >= cfg.text_threshold
        basis = basis_label if mine_hit else ("foreign_only" if foreign_hit else "none")
        eligible = is_pending and matched and mine_hit
        if not is_pending:
            reason = "not pending: named but unchanged" if named else "not pending: unchanged since the last ship"
        elif eligible:
            reason = ("matches a change made in this work" if basis == "mine"
                      else "matches a pending change, but attribution is unavailable")
        elif matched and foreign_hit:
            reason = "matches only a foreign change"
        elif matched:
            reason = "matches by name or description only; no changed term matches the ticket"
        else:
            reason = "pending, but the ticket does not explain it"
        return IntentCandidate(
            uuid=uuid, name=obj.get("name"), type=obj.get("type"), pending=is_pending,
            text_score=text_score, matched=matched,
            strong=eligible and text_score >= cfg.strong_threshold,
            has_change_evidence=mine_hit, named_in_ticket=named,
            matched_terms=matched_terms, evidence_strings=evidence,
            eligible=eligible, eligible_reason=reason, evidence_basis=basis, name_coverage=round(share, 3),
        )

    result: list[IntentCandidate] = []
    pending_ids: set[str] = set()
    for obj in pending:
        pending_ids.add(obj.uuid)
        result.append(score(obj.uuid, {"name": obj.name, "type": obj.type}, is_pending=True))

    others = [
        score(uuid, meta, is_pending=False)
        for uuid, meta in inventory.items()
        if uuid not in pending_ids and meta.get("name")
    ]
    keep = [c for c in others if c.named_in_ticket or c.matched]
    keep.sort(key=lambda c: (-c.text_score, c.name or ""))
    result.extend(keep[:MAX_UNCHANGED_CANDIDATES])

    return IntentResult(
        ticket_terms=[w for w, _ in ticket_pairs],
        candidates=result,
        text_threshold=cfg.text_threshold,
        strong_threshold=cfg.strong_threshold,
        synonyms_source=syn.source,
    )
