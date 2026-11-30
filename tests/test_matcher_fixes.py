"""Matcher and summary fixes (Phase 4 preparation), on PT_interface1 versions 6, 7 and 8.

* v6: label `ri!title`, text "v2: "
* v7: text "v3: " (someone else's save)
* v8: label "PT interface 1" (this ticket's save)

Covered: noise and app-prefix filtering of changed terms, text values that never
match by synonym, quoted text matches, context terms (component and parameter),
the eligible flag, name coverage, and attribution-aware summaries.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from diff_fixtures import DiffWorld, diff_hub
from evidence_support import ADMIN, ctx_for, dt, ver
from picker_diff import (
    ChangeSummary, DefinitionFetcher, context_terms_for, literal_contexts, merge_summaries, summarize_changes,
    summarize_versions,
)
from picker_evidence import PendingObject, PendingResult, Version
from picker_intent import (
    DEFAULT_SYNONYMS_FILE, IntentConfig, Synonyms, distinctive_name_words, load_synonyms, match_intent, norm_phrase,
)
from picking_support import PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, pt_inventory

CUSTOMER_REF = "'recordType!{6d27af6a-2c96-4142-8e88-b3ef0427a699}Customer'"
INPUTS = [{"name": "title", "type": "Text", "multiple": False}]


def iface(label: str, text: str) -> str:
    return (
        "a!sectionLayout(\n"
        "  contents: {\n"
        f"    a!textField(label: {label}, value: ri!title),\n"
        f'    a!richTextDisplayField(value: "{text}" & {CUSTOMER_REF})\n'
        "  }\n"
        ")"
    )


V6 = iface("ri!title", "v2: ")
V7 = iface("ri!title", "v3: ")
V8 = iface('"PT interface 1"', "v3: ")

TICKETS = {
    "label_change": "The screen now shows the label PT interface 1 on the text field.",
    "region": "Customers can now be assigned a region",
    "project": "Update the Project record type",
    "v3": "The v3 heading now shows on the screen",
    "quoted": "The text field label on the interface was changed to PT interface 1",
}
CFG = IntentConfig(0.5, 0.7, DEFAULT_SYNONYMS_FILE)


@pytest.fixture
def world():
    w = DiffWorld()
    w.add(PT_INTERFACE1, "PT_interface1", "INTERFACE", [
        ver(str(n), ADMIN, f"2026-11-{24 + n // 3}T10:0{n % 10}:00+00:00") for n in range(5, 9)])
    for token, body in (("5", V6), ("6", V6), ("7", V7), ("8", V8)):
        w.define(PT_INTERFACE1, token, {"uuid": PT_INTERFACE1, "name": "PT_interface1", "inputs": INPUTS}, body)
    return w


class Classes:
    """An attribution result: version token -> class."""

    def __init__(self, uuid, classes):
        self._uuid = uuid
        self._obj = SimpleNamespace(versions=[SimpleNamespace(token=t, klass=k) for t, k in classes.items()])

    def by_uuid(self):
        return {self._uuid: self._obj}


def pending_iface(tokens=("7", "8"), previous="6"):
    versions = [Version(t, False, ADMIN, dt("2026-11-29T17:00:00Z")) for t in reversed(tokens)]
    obj = PendingObject(uuid=PT_INTERFACE1, name="PT_interface1", type="INTERFACE", source="versions", basis="baseline",
                        pending=versions, ledger_token=tokens[-1], previous_token=previous)
    result = PendingResult(app_uuid="a", env="target", baseline=None, baseline_source=None, scan_from_date=None)
    result.objects = [obj]
    return result


async def summaries_for(world, tmp_path, attribution):
    hub = diff_hub(world)
    return await summarize_changes(ctx_for(hub), pending_iface(), attribution, pt_inventory(), tmpdir=tmp_path / "t")


async def matcher(world, tmp_path, text, attribution="default", **kw):
    if attribution == "default":
        attribution = Classes(PT_INTERFACE1, {"7": "foreign", "8": "mine"})
    run = await summaries_for(world, tmp_path, attribution)
    result = match_intent(
        text, pending_iface().objects, pt_inventory(), summaries=run.by_uuid(), foreign_summaries=run.foreign_by_uuid(),
        config=CFG, synonyms=load_synonyms(DEFAULT_SYNONYMS_FILE), **kw)
    return run, result, result.by_uuid()[PT_INTERFACE1]


# --------------------------------------------------------------------------- #
# 4. Context terms: the component and parameter that hold a text
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("expr,literal,expected", [
    ('a!textField(label: "Name")', "Name", [("a!textField", "label")]),
    ('a!gridField(label: "Projects", emptyGridMessage: "None found")', "None found", [("a!gridField", "emptyGridMessage")]),
    ('a!buttonWidget(label: "Save", style: "PRIMARY")', "Save", [("a!buttonWidget", "label")]),
    ('a!textField(placeholder: "Type here")', "Type here", [("a!textField", "placeholder")]),
    ('a!textField(instructions: "Use letters")', "Use letters", [("a!textField", "instructions")]),
    ('a!richTextDisplayField(value: "Hello")', "Hello", [("a!richTextDisplayField", "value")]),
    ('a!textField(label: if(ri!x, "A", "B"))', "A", [("a!textField", "label")]),
    ('a!gridField(columns: {a!gridColumn(label: "Owner", value: fv!row.o)})', "Owner", [("a!gridColumn", "label")]),
])
def test_literal_contexts_name_the_enclosing_component_and_parameter(expr, literal, expected):
    assert literal_contexts(expr)[literal] == expected


def test_literal_contexts_ignore_comments_and_record_references():
    found = literal_contexts("a!f(/* label: \"no\" */ label: \"yes\", recordType: 'recordType!{x}\"Not\"')")
    assert list(found) == ["yes"]


def test_context_terms_are_readable_and_skip_structure():
    expr = 'a!localVariables(a!textField(label: "Name", style: "STANDARD"))'
    assert context_terms_for([(["Name"], expr)]) == ["text field", "label"]
    assert context_terms_for([(["Name"], 'a!localVariables(a!save("Name"))')]) == []


async def test_the_v7_to_v8_diff_carries_the_literal_and_its_context(world, tmp_path):
    s = await summarize_versions(DefinitionFetcher(ctx_for(diff_hub(world)), tmp_path), obj_type="INTERFACE",
                                 uuid=PT_INTERFACE1, name="PT_interface1", old_token="7", new_token="8",
                                 inventory=pt_inventory())
    assert s.added_literals == ["PT interface 1"] and s.removed_literals == []
    assert s.context_terms == ["text field", "label"]
    assert s.added_terms == ["PT interface 1"]


# --------------------------------------------------------------------------- #
# 1 and 2. Noise, prefix and synonyms
# --------------------------------------------------------------------------- #
async def test_the_app_prefix_is_no_evidence_in_a_changed_text(world, tmp_path):
    _, result, c = await matcher(world, tmp_path, "Add the PT logo to the footer")
    assert "pt" not in c.matched_terms and c.text_score == 0.0


async def test_kind_words_in_a_changed_text_are_no_evidence(world, tmp_path):
    _, _, c = await matcher(world, tmp_path, "the interface looks odd")
    assert c.matched_terms == [] and c.text_score == 0.0


async def test_text_values_never_match_by_synonym(world, tmp_path):
    # "screen" is a synonym of "interface", which is a word in the changed text "PT interface 1"
    _, _, c = await matcher(world, tmp_path, "The screen is too wide")
    assert "screen" not in c.matched_terms and not any("synonym" in e for e in c.evidence_strings)
    assert c.text_score == 0.0 and c.eligible is False


async def test_text_values_match_on_whole_words_when_the_word_is_not_noise(world, tmp_path):
    # "v3:" is the foreign text; a ticket that says "v3" matches it exactly, not "v2"
    _, _, c = await matcher(world, tmp_path, "show v3 only")
    assert any("v3" in e for e in c.evidence_strings)


def test_synonyms_still_apply_to_changed_names_and_context_terms():
    s = ChangeSummary(uuid="u", name="N", type="RECORD_TYPE", added_terms=["region"], context_terms=["button widget"])
    s.details["vocabulary"] = []
    r = match_intent("the territory and the control", [SimpleNamespace(uuid="u", name="N", type="RECORD_TYPE")],
                     pt_inventory(), summaries={"u": s}, config=CFG, synonyms=load_synonyms(DEFAULT_SYNONYMS_FILE))
    c = r.by_uuid()["u"]
    assert "territory" in c.matched_terms
    assert any("territory" in e and "synonym" in e for e in c.evidence_strings)


def test_a_context_term_matches_through_a_synonym_but_adds_little():
    s = ChangeSummary(uuid="u", name="N", type="INTERFACE", added_literals=["Qwerty"], added_terms=["Qwerty"],
                      context_terms=["text field", "label"])
    obj = SimpleNamespace(uuid="u", name="N", type="INTERFACE")
    r = match_intent("the heading changed", [obj], pt_inventory(), summaries={"u": s}, config=CFG,
                     synonyms=load_synonyms(DEFAULT_SYNONYMS_FILE))
    c = r.by_uuid()["u"]
    assert c.matched_terms == ["heading"] and c.text_score < 0.5          # context alone is weak
    assert any("where the text sits" in e and "synonym" in e for e in c.evidence_strings)


# --------------------------------------------------------------------------- #
# 3. Quoted text match
# --------------------------------------------------------------------------- #
async def test_a_whole_changed_text_in_the_ticket_is_a_quoted_text_match(world, tmp_path):
    _, _, c = await matcher(world, tmp_path, TICKETS["quoted"])
    assert any(e.startswith('quoted text match: "PT interface 1"') and "[changed in this work]" in e
               for e in c.evidence_strings)
    assert c.strong and c.eligible and c.has_change_evidence
    assert "PT interface 1" in c.matched_terms


async def test_the_quoted_text_must_be_the_whole_phrase(world, tmp_path):
    _, _, c = await matcher(world, tmp_path, "interface 1 is the thing to fix")
    assert not any(e.startswith("quoted text match") for e in c.evidence_strings)


def test_norm_phrase_keeps_short_tokens_like_v3():
    assert norm_phrase("v3: ") == ["v3"] and norm_phrase("PT interface 1") == ["pt", "interface", "1"]


# --------------------------------------------------------------------------- #
# 7. Attribution-aware summaries
# --------------------------------------------------------------------------- #
async def test_mine_and_foreign_versions_are_summarised_apart(world, tmp_path):
    run, _, _ = await matcher(world, tmp_path, TICKETS["quoted"])
    (mine,) = run.summaries
    (other,) = run.foreign
    assert mine.scope == "mine" and mine.version_range == {"from": "7", "to": "8"}
    assert mine.added_literals == ["PT interface 1"]
    assert other.scope == "foreign" and other.version_range == {"from": "6", "to": "7"}
    assert other.added_literals == ["v3:"] and other.removed_literals == ["v2:"]
    assert run.basis[PT_INTERFACE1] == "attributed"


async def test_a_ticket_term_that_matches_only_a_foreign_change_is_not_strong_or_eligible(world, tmp_path):
    _, _, c = await matcher(world, tmp_path, TICKETS["v3"])
    assert any(e.startswith('quoted text match: "v3:"') and "[foreign change]" in e for e in c.evidence_strings)
    assert c.evidence_basis == "foreign_only" and c.has_change_evidence is False
    assert not c.strong and not c.eligible and c.eligible_reason == "matches only a foreign change"
    assert all("[changed in this work]" not in e for e in c.evidence_strings if "v3" in e)


async def test_evidence_strings_carry_their_source_label(world, tmp_path):
    _, _, c = await matcher(world, tmp_path, "The text field label on the interface says PT interface 1 and v3")
    labels = {("[changed in this work]" in e, "[foreign change]" in e) for e in c.evidence_strings if "quoted" in e}
    assert labels == {(True, False), (False, True)}


async def test_without_attribution_all_pending_versions_are_used_and_it_says_so(world, tmp_path):
    run, _, c = await matcher(world, tmp_path, TICKETS["quoted"], attribution=None)
    (s,) = run.summaries
    assert s.scope == "all" and s.version_range == {"from": "6", "to": "8"} and run.foreign == []
    assert s.details["attribution"].startswith("unavailable") and run.basis[PT_INTERFACE1] == "all_pending_no_attribution"
    assert set(s.added_literals) == {"PT interface 1", "v3:"}
    assert any("[pending change, attribution unavailable]" in e for e in c.evidence_strings)
    assert c.eligible and c.evidence_basis == "all" and "attribution is unavailable" in c.eligible_reason


async def test_all_unknown_classes_also_fall_back(world, tmp_path):
    run, _, _ = await matcher(world, tmp_path, "x", attribution=Classes(PT_INTERFACE1, {"7": "unknown", "8": "unknown"}))
    assert run.basis[PT_INTERFACE1] == "all_pending_no_attribution"


async def test_an_object_with_only_foreign_saves_is_summarised_as_foreign(world, tmp_path):
    run, _, c = await matcher(world, tmp_path, TICKETS["quoted"], attribution=Classes(PT_INTERFACE1, {"7": "foreign", "8": "foreign"}))
    (s,) = run.summaries
    assert s.scope == "foreign" and run.foreign == [] and not c.eligible and not c.strong
    assert c.evidence_basis == "foreign_only"


def test_merged_steps_keep_the_first_from_and_last_to():
    a = ChangeSummary("u", "n", "INTERFACE", version_range={"from": "1", "to": "2"}, added_terms=["x"], summary_text="a")
    b = ChangeSummary("u", "n", "INTERFACE", version_range={"from": "2", "to": "3"}, added_terms=["x", "y"],
                      is_breaking=True, summary_text="b")
    m = merge_summaries([a, b], "mine")
    assert m.version_range == {"from": "1", "to": "3"} and m.added_terms == ["x", "y"] and m.is_breaking
    assert m.summary_text == "a; b" and merge_summaries([], "mine") is None


# --------------------------------------------------------------------------- #
# 5. Eligible flag
# --------------------------------------------------------------------------- #
async def test_the_five_tickets_on_the_live_shaped_history(world, tmp_path):
    _, r1, c1 = await matcher(world, tmp_path, TICKETS["label_change"])
    assert c1.eligible and c1.strong and c1.has_change_evidence
    assert "screen" not in c1.matched_terms and "pt" not in c1.matched_terms
    assert {"label", "text"} <= set(c1.matched_terms) and "PT interface 1" in c1.matched_terms
    _, r2, c2 = await matcher(world, tmp_path, TICKETS["region"])
    assert c2.matched_terms == [] and not c2.eligible
    _, r3, c3 = await matcher(world, tmp_path, TICKETS["project"])
    assert c3.matched_terms == [] and not c3.eligible
    _, r4, c4 = await matcher(world, tmp_path, TICKETS["v3"])
    assert not c4.eligible and not c4.strong
    _, r5, c5 = await matcher(world, tmp_path, TICKETS["quoted"])
    assert c5.eligible and c5.strong


async def test_a_not_pending_object_is_never_strong_or_eligible(world, tmp_path):
    _, r, _ = await matcher(world, tmp_path, TICKETS["project"])
    project = next(c for c in r.candidates if c.name == "Project")
    assert project.pending is False and project.named_in_ticket and project.matched
    assert not project.strong and not project.eligible and project.eligible_reason == "not pending: named but unchanged"
    other = match_intent("nothing to see", [], pt_inventory(), config=CFG, synonyms=Synonyms())
    assert all(not c.eligible and not c.strong for c in other.candidates)


async def test_a_pending_object_the_ticket_does_not_explain_says_so(world, tmp_path):
    _, _, c = await matcher(world, tmp_path, TICKETS["region"])
    assert c.eligible is False and c.eligible_reason == "pending, but the ticket does not explain it"


def test_every_candidate_has_the_flag_and_a_reason():
    r = match_intent("dashboard", [SimpleNamespace(uuid=PT_DASHBOARD, name="PT_Dashboard", type="INTERFACE")],
                     pt_inventory(), config=CFG, synonyms=Synonyms())
    for c in r.candidates:
        d = c.to_dict()
        assert isinstance(d["eligible"], bool) and d["eligible_reason"]


# --------------------------------------------------------------------------- #
# 6. Name coverage
# --------------------------------------------------------------------------- #
NAME_INV = {"1": {"name": "PT Create Project", "type": "PROCESS_MODEL"}, "2": {"name": "Project", "type": "RECORD_TYPE"},
            "3": {"name": "PT_ProjectList", "type": "INTERFACE"},
            **{f"x{i}": {"name": f"PT_Thing{i}", "type": "INTERFACE"} for i in range(6)}}


def names(text, pending=()):
    r = match_intent(text, list(pending), NAME_INV, config=CFG, synonyms=Synonyms())
    return {c.name: c for c in r.candidates}


def test_a_partial_name_scores_clearly_lower_than_a_full_name():
    by = names("Update the Project record type")
    assert by["Project"].named_in_ticket and by["Project"].text_score == 0.7364
    pm = by.get("PT Create Project")
    assert pm is None or (not pm.named_in_ticket and pm.text_score < 0.2 and pm.name_coverage == 0.5)


def test_named_in_ticket_needs_the_full_distinctive_name_and_keeps_verbs():
    assert names("create a project")["PT Create Project"].named_in_ticket
    assert distinctive_name_words("PT Create Project", {"pt"}) == (["create", "project"], True)
    assert distinctive_name_words("PT_interface1", {"pt"}) == (["interface", "1"], False)


def test_the_partial_name_says_how_much_it_covers():
    pm = SimpleNamespace(uuid="1", name="PT Create Project", type="PROCESS_MODEL")
    c = names("Update the Project record type", [pm])["PT Create Project"]
    assert any("1 of 2 distinctive words" in e and "partial name" in e for e in c.evidence_strings)
    assert c.named_in_ticket is False and c.matched is False and c.name_coverage == 0.5
