"""Today's text inference (`infer_objects_from_text`) against the real Project
Tracker inventory.

These pin current behavior, including known gaps, so Phase 3 changes are
deliberate. Tests named `..._current_gap` document behavior v2 is meant to
change; update them when it does.
"""

from __future__ import annotations

import pytest

import appian_webhook_server as a
from picking_support import (
    CUSTOMER,
    PROJECT,
    PT_CREATE_TASK,
    PT_DASHBOARD,
    PT_PROJECTLIST,
    PT_TESTTT,
    TASK,
    pt_inventory,
)


def infer(text: str):
    accepted, rejected = a.infer_objects_from_text(text, pt_inventory())
    return accepted, rejected


def by_uuid(matches):
    return {m.uuid: m for m in matches}


# --------------------------------------------------------------------------- #
# Accepted matches and confidence
# --------------------------------------------------------------------------- #
def test_record_type_named_with_type_hint_is_high():
    accepted, _ = infer("I changed the Project record type by adding a region field")
    assert [m.uuid for m in accepted] == [PROJECT]
    assert accepted[0].confidence == "high"
    assert "record type" in accepted[0].evidence


def test_distinctive_name_written_out_is_exact():
    accepted, _ = infer("Fixed sorting on PT_ProjectList")
    assert [m.uuid for m in accepted] == [PT_PROJECTLIST]
    assert accepted[0].confidence == "exact"


def test_multi_word_process_model_subsumes_the_single_word_record_type():
    accepted, rejected = infer("Updated the task creation process model")
    assert [m.uuid for m in accepted] == [PT_CREATE_TASK]
    assert accepted[0].confidence == "high"
    superseded = by_uuid(rejected)[TASK]
    assert "superseded by the more specific PT Create Task" in superseded.evidence


def test_type_hint_for_a_different_type_lowers_confidence():
    accepted, _ = infer("Changed the Customer interface colors")
    assert [m.uuid for m in accepted] == [CUSTOMER]
    assert accepted[0].confidence == "low"
    assert "interface" in accepted[0].evidence


def test_prefix_dropped_single_word_name_is_medium():
    accepted, _ = infer("The dashboard shows wrong counts")
    assert [m.uuid for m in accepted] == [PT_DASHBOARD]
    assert accepted[0].confidence == "medium"


def test_plural_matches_by_shared_prefix():
    accepted, _ = infer("All projects should be archived")
    assert PROJECT in by_uuid(accepted)


def test_results_are_ordered_by_confidence_then_name():
    accepted, _ = infer("Fixed PT_ProjectList and the Customer record type")
    assert [m.uuid for m in accepted] == [PT_PROJECTLIST, CUSTOMER]
    assert [m.confidence for m in accepted] == ["exact", "high"]


# --------------------------------------------------------------------------- #
# Refusals
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("text", ["", "   ", "\n"])
def test_blank_text_matches_nothing(text):
    assert infer(text) == ([], [])


def test_unrelated_text_matches_nothing():
    assert infer("Refactored the login page styling") == ([], [])


def test_only_inventory_objects_can_match():
    accepted, rejected = infer("Changed the Invoice record type and the Region constant")
    assert accepted == [] and rejected == []


# --------------------------------------------------------------------------- #
# Known gaps (documented, to be changed by v2)
# --------------------------------------------------------------------------- #
def test_user_perspective_grid_wording_misses_the_list_interface_current_gap():
    # Gap 4: no synonyms, descriptions unused. "grid" is in PT_ProjectList's
    # description ("A searchable grid of all projects") but only names match.
    accepted, _ = infer("The projects grid needs a region column")
    assert [m.uuid for m in accepted] == [PROJECT]
    assert PT_PROJECTLIST not in by_uuid(accepted)


def test_test_objects_are_not_filtered_current_gap():
    # No test/scratch denylist yet (plan 3.8 adds TEST_OBJECT_DENYLIST).
    accepted, _ = infer("Tried something in PT_testtt")
    assert [m.uuid for m in accepted] == [PT_TESTTT]


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "name_token, text_token, expected",
    [
        ("project", "project", True),
        ("project", "projects", True),
        ("create", "creation", True),
        ("task", "tasks", True),
        ("task", "taste", False),   # short words need 4 shared characters
        ("list", "listing", True),
        ("project", "pt_projectlist", False),
    ],
)
def test_tokens_match(name_token, text_token, expected):
    assert a.tokens_match(name_token, text_token) is expected


def test_name_variants_drop_the_app_prefix():
    assert a.name_variants("PT_ProjectList") == [["PT", "Project", "List"], ["Project", "List"]]
    assert a.name_variants("PT_ARTIFACTS_FOLDER") == [["PT", "ARTIFACTS", "FOLDER"], ["ARTIFACTS", "FOLDER"]]
    assert a.name_variants("Project") == [["Project"]]


def test_distinctive_names():
    assert a._is_distinctive_name("PT_Dashboard")
    assert a._is_distinctive_name("PT Create Task")
    assert not a._is_distinctive_name("Project")


def test_type_hints():
    assert a.detect_type_hints("the task creation process model") == {"PROCESS_MODEL"}
    assert a.detect_type_hints("Project recordtype and an interface") == {"RECORD_TYPE", "INTERFACE"}
    assert a.detect_type_hints("the dashboard grid") == set()
