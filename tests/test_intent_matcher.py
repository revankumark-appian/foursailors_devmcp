"""The deterministic intent matcher (Phase 3, shadow mode).

Covers normalisation, the synonym file (PyYAML and the built-in fallback parser),
the weights, and the three scenarios from plan v2.1 that need only text:

  1. an additive field and a ticket written in the user's words
  5. a developer changed an object the ticket does not explain
  6. the ticket names an object that has not changed since the last ship
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from picker_diff import ChangeSummary
from picker_intent import (
    DEFAULT_SYNONYMS_FILE, IntentConfig, Synonyms, build_vocabulary, common_name_stems, load_synonyms, match_intent,
    parse_simple_yaml, singularize, split_words, stem, tokenize,
)
from picking_support import CUSTOMER, PROJECT, PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, pt_inventory

CFG = IntentConfig(text_threshold=0.5, strong_threshold=0.7, synonyms_file=DEFAULT_SYNONYMS_FILE)


def obj(uuid, name, type_="INTERFACE"):
    return SimpleNamespace(uuid=uuid, name=name, type=type_)


def summary(uuid, name, type_, *, added=(), removed=(), vocab=()):
    s = ChangeSummary(uuid=uuid, name=name, type=type_, added_terms=list(added), removed_terms=list(removed))
    s.details["vocabulary"] = list(vocab)
    return s


def match(text, pending, summaries=None, descriptions=None, inv=None, syn=None):
    return match_intent(text, pending, inv if inv is not None else pt_inventory(),
                        summaries={s.uuid: s for s in summaries or []}, descriptions=descriptions,
                        config=CFG, synonyms=syn if syn is not None else load_synonyms(DEFAULT_SYNONYMS_FILE))


# --------------------------------------------------------------------------- #
# Normalisation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("word,expected", [
    ("regions", "region"), ("entries", "entry"), ("classes", "class"), ("status", "status"),
    ("process", "process"), ("analysis", "analysis"), ("grid", "grid"), ("ids", "ids"),
])
def test_singularize(word, expected):
    assert singularize(word) == expected


def test_stem_is_a_four_character_prefix():
    assert stem("regions") == stem("regional") == "regi"
    assert stem("id") == "id"


def test_split_words_handles_camel_snake_and_acronyms():
    assert split_words("PT_ProjectList") == ["pt", "project", "list"]
    assert split_words("getHTTPResponse2") == ["get", "http", "response", "2"]


def test_tokenize_drops_stopwords_and_generic_verbs():
    words = [w for w, _ in tokenize("I added a new Region field to the Customers")]
    assert words == ["region", "customer"]


# --------------------------------------------------------------------------- #
# Synonyms
# --------------------------------------------------------------------------- #
SYN_TEXT = """
# comment
groups:
  - [grid, list, table]   # trailing comment
  - dropdown, picklist
phrases:
  "drop down": dropdown
  pick list: picklist
"""


def test_the_fallback_parser_reads_groups_and_phrases():
    data = parse_simple_yaml(SYN_TEXT)
    assert data["groups"] == [["grid", "list", "table"], ["dropdown", "picklist"]]
    assert data["phrases"] == {"drop down": "dropdown", "pick list": "picklist"}


def test_the_fallback_parser_agrees_with_pyyaml_on_the_shipped_file():
    yaml = pytest.importorskip("yaml")
    text = DEFAULT_SYNONYMS_FILE.read_text(encoding="utf-8")
    assert parse_simple_yaml(text)["groups"] == yaml.safe_load(text)["groups"]
    assert parse_simple_yaml(text)["phrases"] == yaml.safe_load(text)["phrases"]


def test_the_shipped_synonym_file_has_the_starter_groups():
    syn = load_synonyms(DEFAULT_SYNONYMS_FILE)
    key = syn.key
    assert key(stem("grid")) == key(stem("list")) == key(stem("table"))
    assert key(stem("dropdown")) == key(stem("picklist")) == key(stem("select"))
    assert key(stem("page")) == key(stem("screen")) == key(stem("form")) == key(stem("interface"))
    assert key(stem("priority")) == key(stem("severity"))
    assert key(stem("grid")) != key(stem("page"))
    assert syn.apply_phrases("a Drop Down and a pick list") == "a dropdown and a picklist"
    assert syn.apply_phrases("fix ProjectList") == "fix ProjectList"          # case kept for camelCase splitting


def test_load_synonyms_without_pyyaml_uses_the_builtin_parser(monkeypatch, tmp_path):
    import builtins

    real = builtins.__import__

    def no_yaml(name, *a, **kw):
        if name == "yaml":
            raise ImportError("no yaml")
        return real(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_yaml)
    path = tmp_path / "s.yaml"
    path.write_text(SYN_TEXT, encoding="utf-8")
    syn = load_synonyms(path)
    assert syn.key(stem("grid")) == syn.key(stem("table")) and syn.source == "s.yaml"


def test_a_missing_or_broken_synonym_file_gives_no_synonyms_and_no_error(tmp_path):
    assert load_synonyms(tmp_path / "nope.yaml").groups == []
    bad = tmp_path / "bad.yaml"
    bad.write_text("groups: [unterminated\n  - [a, b\n", encoding="utf-8")
    assert isinstance(load_synonyms(bad), Synonyms)
    assert load_synonyms(None).source == "none"


def test_config_reads_the_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("TEXT_MATCH_THRESHOLD", "0.4")
    monkeypatch.setenv("TEXT_MATCH_STRONG_THRESHOLD", "0.9")
    monkeypatch.setenv("PICKER_SYNONYMS_FILE", str(tmp_path / "x.yaml"))
    cfg = IntentConfig.from_env()
    assert (cfg.text_threshold, cfg.strong_threshold, cfg.synonyms_file.name) == (0.4, 0.9, "x.yaml")
    monkeypatch.setenv("TEXT_MATCH_THRESHOLD", "not a number")
    assert IntentConfig.from_env().text_threshold == 0.5


# --------------------------------------------------------------------------- #
# Vocabulary
# --------------------------------------------------------------------------- #
def test_the_vocabulary_ranks_change_terms_above_field_name_and_description_terms():
    s = summary(PROJECT, "Project", "RECORD_TYPE", added=["region"], vocab=["region", "status"])
    vocab = build_vocabulary({"name": "Project"}, s, "Tracks delivery work", Synonyms(), set())
    assert vocab[stem("region")].kind == "change"              # also a field name, but the change wins
    assert vocab[stem("status")].kind == "field"
    assert vocab[stem("delivery")].kind == "description"
    assert stem("project") not in vocab                        # names are scored by coverage, not word by word


def test_common_name_stems_finds_the_application_prefix():
    inv = {f"u{i}": {"name": f"PT_Thing{i}", "type": "INTERFACE"} for i in range(8)}
    assert stem("pt") in common_name_stems(inv)
    assert common_name_stems({"a": {"name": "PT_A"}}) == set()          # too few names to say


# --------------------------------------------------------------------------- #
# Scoring
# --------------------------------------------------------------------------- #
def test_text_score_follows_the_documented_curve():
    s = summary(PROJECT, "Project", "RECORD_TYPE", added=["region"])
    result = match("region", [obj(PROJECT, "Project", "RECORD_TYPE")], [s])
    (c,) = result.candidates
    assert c.text_score == round(1 - math.exp(-3.0 / 3.0), 4)


def test_scenario_1_an_additive_field_matches_a_ticket_in_the_users_words():
    """The developer added `region`; the ticket talks about territory and sales areas."""
    s = summary(PROJECT, "Project", "RECORD_TYPE", added=["region", "Sales Region"], vocab=["name1", "status", "region"])
    unrelated = summary(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", added=["Project Tracker"])
    result = match("Sales managers need to see which territory each project belongs to",
                   [obj(PROJECT, "Project", "RECORD_TYPE"), obj(PT_DASHBOARD, "PT_Dashboard")], [s, unrelated])
    project = result.by_uuid()[PROJECT]
    assert project.matched and project.has_change_evidence
    assert "territory" in project.matched_terms
    assert any("territory" in e and "synonym" in e and "changed in this work" in e for e in project.evidence_strings)
    assert result.by_uuid()[PT_DASHBOARD].text_score < project.text_score


def test_scenario_1_without_the_synonym_file_the_same_ticket_does_not_match():
    s = summary(PROJECT, "Project", "RECORD_TYPE", added=["region"])
    result = match("which territory each project belongs to", [obj(PROJECT, "Project", "RECORD_TYPE")], [s], syn=Synonyms())
    assert not any(t == "territory" for t in result.by_uuid()[PROJECT].matched_terms)


def test_scenario_5_a_change_the_ticket_does_not_explain_scores_low_and_has_no_evidence():
    """A developer also touched the Task record type; the ticket is about the dashboard title."""
    dash = summary(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", added=["Project Tracker"], removed=["Project Tracker Dashboard"])
    task = summary("94650f22-bcd9-4361-9b3b-cf7e160baeb4", "Task", "RECORD_TYPE", added=["priority"], vocab=["priority"])
    result = match("Shorten the dashboard title to Project Tracker",
                   [obj(PT_DASHBOARD, "PT_Dashboard"), obj(task.uuid, "Task", "RECORD_TYPE")], [dash, task])
    by = result.by_uuid()
    assert by[PT_DASHBOARD].matched and by[PT_DASHBOARD].has_change_evidence
    assert not by[task.uuid].matched and by[task.uuid].matched_terms == [] and by[task.uuid].evidence_strings == []
    assert by[task.uuid].pending is True


def test_scenario_6_an_object_named_in_the_ticket_that_has_not_changed_is_listed_as_not_pending():
    result = match("The ProjectList interface should keep working as before; fix the dashboard title",
                   [obj(PT_DASHBOARD, "PT_Dashboard")],
                   [summary(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", added=["Project Tracker"])])
    named = result.by_uuid()[PT_PROJECTLIST]
    assert named.pending is False and named.named_in_ticket and named.matched
    assert not named.has_change_evidence and not named.strong
    assert any('names "PT_ProjectList"' in e for e in named.evidence_strings)


def test_a_change_term_outweighs_a_name_term():
    s = summary(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", added=["subtitle"])
    by_change = match("add a subtitle", [obj(PT_DASHBOARD, "PT_Dashboard")], [s]).candidates[0]
    by_name = match("tweak the dashboard", [obj(PT_DASHBOARD, "PT_Dashboard")], []).candidates[0]
    assert by_change.matched_terms == ["subtitle"] and by_name.matched_terms == ["dashboard"]
    assert by_change.text_score == round(1 - math.exp(-3.0 / 3.0), 4)
    assert by_change.has_change_evidence and not by_name.has_change_evidence


def test_the_kind_of_object_in_a_name_is_not_a_name_match():
    c = match("tweak the interface", [obj(PT_INTERFACE1, "PT_interface1")], []).candidates[0]
    assert c.matched_terms == [] and not c.named_in_ticket and c.text_score == 0.0


def test_a_ticket_may_leave_off_the_application_prefix():
    c = match("fix ProjectList", [], inv=pt_inventory()).by_uuid()[PT_PROJECTLIST]
    assert c.named_in_ticket


def test_strong_needs_change_evidence_not_just_a_high_name_score():
    cand = match("update the dashboard", [obj(PT_DASHBOARD, "PT_Dashboard")], []).candidates[0]
    assert cand.named_in_ticket and cand.text_score >= 0.7 and not cand.strong
    s = summary(PT_INTERFACE1, "PT_interface1", "INTERFACE", added=["subtitle", "title"])
    strong = match("add subtitle and title", [obj(PT_INTERFACE1, "PT_interface1")], [s]).candidates[0]
    assert strong.strong and strong.has_change_evidence


def test_descriptions_count_a_little():
    c = match("loan approval", [obj(PT_INTERFACE1, "PT_interface1")], descriptions={PT_INTERFACE1: "Loan approval screen"}).candidates[0]
    assert c.matched_terms and "object description" in c.evidence_strings[0]


def test_removed_terms_count_as_change_evidence():
    s = summary(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", removed=["Legacy banner"])
    c = match("remove the legacy banner", [obj(PT_DASHBOARD, "PT_Dashboard")], [s]).candidates[0]
    assert c.has_change_evidence and c.matched


def test_a_name_shared_by_most_objects_is_not_evidence():
    inv = {f"u{i}": {"name": f"PT_Thing{i}", "type": "INTERFACE"} for i in range(10)}
    result = match("update the PT screen", [obj("u1", "PT_Thing1")], inv=inv)
    assert result.candidates[0].matched_terms == []


def test_phrases_are_rewritten_before_matching():
    s = summary(PT_INTERFACE1, "PT_interface1", "INTERFACE", added=["picklist"])
    c = match("make it a pick list", [obj(PT_INTERFACE1, "PT_interface1")], [s]).candidates[0]
    assert c.matched and c.has_change_evidence


def test_unchanged_objects_are_capped_and_sorted_by_score():
    words = [f"{chr(97 + i // 26)}{chr(97 + i % 26)}vxing" for i in range(40)]      # 40 names with distinct stems
    inv = {f"u{i}": {"name": w, "type": "INTERFACE"} for i, w in enumerate(words)}
    result = match(" ".join(words), [], inv=inv)
    assert len(result.candidates) == 15 and all(not c.pending for c in result.candidates)
    scores = [c.text_score for c in result.candidates]
    assert scores == sorted(scores, reverse=True)


def test_an_empty_ticket_matches_nothing():
    result = match("", [obj(PT_DASHBOARD, "PT_Dashboard")], [summary(PT_DASHBOARD, "PT_Dashboard", "INTERFACE", added=["x1"])])
    assert result.ticket_terms == [] and [c.text_score for c in result.candidates] == [0.0]


def test_the_result_serialises_with_thresholds_and_the_synonym_source():
    d = match("dashboard", [obj(PT_DASHBOARD, "PT_Dashboard")]).to_dict()
    assert d["text_threshold"] == 0.5 and d["strong_threshold"] == 0.7 and d["synonyms"] == DEFAULT_SYNONYMS_FILE.name
    assert set(d["candidates"][0]) >= {"uuid", "name", "type", "pending", "text_score", "matched_terms", "evidence_strings",
                                       "strong", "has_change_evidence", "named_in_ticket"}


def test_customer_record_type_in_the_inventory_is_reachable():
    assert CUSTOMER in pt_inventory() and PT_REV in pt_inventory()
