"""Shared support for the object-picking tests.

* `ScriptedHub`: a stand-in for `McpHub` whose tool responses are scripted.
  Every call is recorded, and a tool with no script fails the test, so a test
  proves exactly which MCP tools a code path touches.
* Project Tracker fixtures: response shapes captured read-only from the live
  Dev MCP on 2026-11-25 (see docs/object-picking/spike-findings.md). Object
  names, UUIDs, descriptions, bucket shapes and dependents row counts and types
  are real. Breadcrumb line numbers were derived from the real interface
  definitions.

Not a test module (no `test_` prefix), so pytest does not collect it. It is
importable from the tests because pytest puts `tests/` on sys.path.
"""

from __future__ import annotations

import asyncio
import copy
from typing import Any

import appian_webhook_server as a

# --------------------------------------------------------------------------- #
# Project Tracker identifiers (real)
# --------------------------------------------------------------------------- #
PT_APP_UUID = "_a-0000f098-a220-8000-9ba8-011c48011c48_8278"
SANDOX_APP_UUID = "490dbff9-c478-4988-add6-0350cdd0d1af"

CUSTOMER = "6d27af6a-2c96-4142-8e88-b3ef0427a699"
EMPLOYEE = "79a76058-260b-4f7d-917d-57aaf037313b"
PROJECT = "bb89681e-bbb8-4ca2-bb16-0b621363761b"
TASK = "94650f22-bcd9-4361-9b3b-cf7e160baeb4"
PT_DASHBOARD = "_a-0000f098-a220-8000-9ba8-011c48011c48_8347"
PT_PROJECTLIST = "_a-0000f098-a220-8000-9ba8-011c48011c48_8353"
PT_INTERFACE1 = "_a-0000f098-a220-8000-9ba8-011c48011c48_10690"
PT_CREATE_PROJECT = "0000f0a0-2951-8000-f9e1-7f0000014e7a"
PT_CREATE_TASK = "0000f0a0-2953-8000-f9e3-7f0000014e7a"
PT_REVAN_TEST = "0002f0c1-0f27-8000-f9e5-7f0000014e7a"
PT_TESTTT = "0002f0c2-4bc7-8000-f9e7-7f0000014e7a"
PT_REVC = "_a-0000f098-a220-8000-9ba8-011c48011c48_10635"
PT_ARTIFACTS_FOLDER = "_a-0000f098-a220-8000-9ba8-011c48011c48_8305"
PT_REV = "_a-0000f098-a220-8000-9ba8-011c48011c48_10671"

PT_PROCESS_NAMES = {
    PT_CREATE_PROJECT: "PT Create Project",
    PT_CREATE_TASK: "PT Create Task",
    PT_REVAN_TEST: "PT_revan_test",
    PT_TESTTT: "PT_testtt",
}

PT_PACKAGEABLE = {
    CUSTOMER, EMPLOYEE, PROJECT, TASK,
    PT_DASHBOARD, PT_PROJECTLIST, PT_INTERFACE1,
    PT_CREATE_PROJECT, PT_CREATE_TASK, PT_REVAN_TEST, PT_TESTTT,
    PT_REVC, PT_ARTIFACTS_FOLDER, PT_REV,
}

# `listApplicationObjects(appUuid=PT, objectTypes=<APP_INVENTORY_KEYS>)`.
# Real items; buckets the app has none of come back as {total: 0, items: []}.
_PT_APPLICATION_OBJECTS: dict[str, Any] = {
    "recordTypes": {"total": 4, "items": [
        {"uuid": CUSTOMER, "name": "Customer",
         "description": "A customer company that projects are delivered for.", "pluralName": "Customers"},
        {"uuid": EMPLOYEE, "name": "Employee",
         "description": "An employee who can be assigned to tasks.", "pluralName": "Employees"},
        {"uuid": PROJECT, "name": "Project",
         "description": "A project delivered for a customer.", "pluralName": "Projects"},
        {"uuid": TASK, "name": "Task",
         "description": "A unit of work within a project, optionally assigned to an employee.",
         "pluralName": "Tasks"},
    ]},
    "interfaces": {"total": 3, "items": [
        {"uuid": PT_DASHBOARD, "name": "PT_Dashboard",
         "description": "Summary dashboard showing record counts for the Project Tracker app."},
        {"uuid": PT_PROJECTLIST, "name": "PT_ProjectList", "description": "A searchable grid of all projects."},
        {"uuid": PT_INTERFACE1, "name": "PT_interface1", "description": ""},
    ]},
    "expressionRules": {"total": 1, "items": [
        {"uuid": PT_REVC, "name": "PT_revc", "description": ""},
    ]},
    # Process model names and descriptions come back localized.
    "processModels": {"total": 4, "items": [
        {"uuid": PT_CREATE_PROJECT, "name": {"en_US": "PT Create Project"},
         "description": {"en_US": "Creates a new project record for a customer."}},
        {"uuid": PT_CREATE_TASK, "name": {"en_US": "PT Create Task"},
         "description": {"en_US": "Creates a new task within a project and assigns it to an employee."}},
        {"uuid": PT_REVAN_TEST, "name": {"en_US": "PT_revan_test"}, "description": {}},
        {"uuid": PT_TESTTT, "name": {"en_US": "PT_testtt"}, "description": {"en_US": ""}},
    ]},
    "constants": {"total": 2, "items": [
        {"uuid": PT_ARTIFACTS_FOLDER, "name": "PT_ARTIFACTS_FOLDER", "type": "FOLDER",
         "value": "_a-0000f098-a220-8000-9ba8-011c48011c48_8299", "description": "", "multiple": False},
        {"uuid": PT_REV, "name": "PT_rev", "type": "INTEGER", "value": 1, "description": "", "multiple": False},
    ]},
    "sites": {"total": 0, "items": []},
    "portals": {"total": 0, "items": []},
    "webApis": {"total": 0, "items": []},
    "connectedSystems": {"total": 0, "items": []},
    "integrations": {"total": 0, "items": []},
    "dataStores": {"total": 0, "items": []},
    "customDataTypes": {"total": 0, "items": []},
    "documents": {"total": 0, "items": []},
}

_APP_ROW = {"uuid": PT_APP_UUID, "type": "APPLICATION", "name": "Project Tracker",
            "breadcrumb": "Application Content"}


def _iface_rows(uuid: str, name: str, lines: list[int]) -> list[dict[str, Any]]:
    return [
        {"uuid": uuid, "type": "INTERFACE", "name": name, "breadcrumb": f"Interface Definition > Line: {n}"}
        for n in lines
    ]


# `getObjectDependents(object=X)`: one row per reference site, as the real tool
# returns them. The application row is always present.
_PT_DEPENDENTS: dict[str, list[dict[str, Any]]] = {
    # 12 rows, 4 distinct objects (PT_ProjectList references Project 9 times).
    PROJECT: [
        _APP_ROW,
        *_iface_rows(PT_PROJECTLIST, "PT_ProjectList", [11, 15, 16, 20, 21, 25, 26, 31, 32]),
        *_iface_rows(PT_DASHBOARD, "PT_Dashboard", [7]),
        {"uuid": TASK, "type": "RECORD_TYPE", "name": "Task",
         "breadcrumb": "Record Type Relationship > Related Record Type"},
    ],
    CUSTOMER: [
        _APP_ROW,
        *_iface_rows(PT_DASHBOARD, "PT_Dashboard", [3]),
        {"uuid": PROJECT, "type": "RECORD_TYPE", "name": "Project",
         "breadcrumb": "Record Type Relationship > Related Record Type"},
    ],
    EMPLOYEE: [
        _APP_ROW,
        *_iface_rows(PT_DASHBOARD, "PT_Dashboard", [15]),
        {"uuid": TASK, "type": "RECORD_TYPE", "name": "Task",
         "breadcrumb": "Record Type Relationship > Related Record Type"},
    ],
    TASK: [_APP_ROW, *_iface_rows(PT_DASHBOARD, "PT_Dashboard", [11])],
    PT_REV: [
        _APP_ROW,
        {"uuid": PT_REVC, "type": "FREEFORM_RULE", "name": "PT_revc",
         "breadcrumb": "Expression Rule Definition > Line: 1"},
    ],
}

# `listApplications(query="Project Tracker")`: real shape.
_LIST_APPLICATIONS = {
    "items": [
        {"uuid": "SYSTEM_APPLICATIONS_HOME", "name": "Home", "description": "This is the Home Application",
         "prefix": "", "urlIdentifier": "home"},
        {"uuid": PT_APP_UUID, "name": "Project Tracker",
         "description": "Simple project tracking app with customers, projects, tasks and employees.",
         "prefix": "PT", "urlIdentifier": "utFgKQ"},
        {"uuid": SANDOX_APP_UUID, "name": "sandox", "description": "", "prefix": "S", "urlIdentifier": "o1xPew"},
    ],
    "total": 3, "limit": 50, "offset": 0,
}

VALIDATION_CLEAN = {"hasErrors": False, "errors": [], "hasWarnings": False, "warnings": []}


def pt_application_objects() -> dict[str, Any]:
    """A fresh copy of the Project Tracker `listApplicationObjects` response."""
    return copy.deepcopy(_PT_APPLICATION_OBJECTS)


def pt_inventory() -> dict[str, dict[str, Any]]:
    """The inventory the loader builds from the fixture: identifier -> {name, type}."""
    inventory: dict[str, dict[str, Any]] = {}
    for key, obj_type in a.APP_INVENTORY_KEYS.items():
        for item in _PT_APPLICATION_OBJECTS[key]["items"]:
            inventory[item["uuid"]] = {"name": a._localized(item["name"]), "type": obj_type}
    return inventory


def pt_inventory_with_cdts(*cdts: tuple[str, str]) -> dict[str, dict[str, Any]]:
    """The Project Tracker inventory plus CDTs given as (typeReference, name)."""
    inventory = pt_inventory()
    for type_reference, name in cdts:
        inventory[type_reference] = {"name": name, "type": "DATA_TYPE", "typeReference": type_reference}
    return inventory


def pt_application_objects_with_cdts(*cdts: tuple[str, str]) -> dict[str, Any]:
    """`listApplicationObjects` for Project Tracker plus CDTs (real CDT item shape)."""
    listing = pt_application_objects()
    items = [
        {"typeReference": ref, "name": name, "id": 900 + i, "description": "", "isHidden": False}
        for i, (ref, name) in enumerate(cdts)
    ]
    listing["customDataTypes"] = {"total": len(items), "items": items}
    return listing


def pt_dependents(obj: str) -> dict[str, Any]:
    """`getObjectDependents` for a Project Tracker object.

    Objects nothing references return just the application row, as the real
    tool does for PT_Dashboard, the process models, PT_revc and so on.
    """
    rows = copy.deepcopy(_PT_DEPENDENTS.get(obj, [_APP_ROW]))
    return {"object": obj, "dependents": rows, "totalCount": len(rows)}


# --------------------------------------------------------------------------- #
# Scripted hub
# --------------------------------------------------------------------------- #
Response = Any  # a value, an exception instance to raise, or a callable(args) -> value


class ScriptedHub:
    """Stand-in for `McpHub`.

    `responses` maps a tool name to a fixed value, an exception instance to
    raise, or a callable taking the call's arguments. Calling a tool with no
    script raises AssertionError, which fails the test.
    """

    def __init__(self, responses: dict[str, Response] | None = None):
        self.responses: dict[str, Response] = dict(responses or {})
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(self, server: str, tool: str, arguments: dict[str, Any] | None = None, **kw: Any) -> Any:
        args = dict(arguments or {})
        self.calls.append((server, tool, args))
        # Yield like a real MCP round trip, so concurrent runs actually interleave.
        await asyncio.sleep(0)
        if tool not in self.responses:
            raise AssertionError(f"unexpected MCP call {server}.{tool}({args})")
        value = self.responses[tool]
        if callable(value) and not isinstance(value, BaseException):
            value = value(args)
        if isinstance(value, BaseException):
            raise value
        return copy.deepcopy(value)

    def tools(self) -> list[str]:
        """Tool names in call order."""
        return [tool for _, tool, _ in self.calls]

    def args_for(self, tool: str) -> list[dict[str, Any]]:
        return [args for _, t, args in self.calls if t == tool]


def pt_hub(**overrides: Response) -> ScriptedHub:
    """A hub scripted with the Project Tracker fixtures.

    Includes the two write tools so a *real* run can be exercised; dry-run tests
    assert they were never called.
    """
    responses: dict[str, Response] = {
        "listApplications": _LIST_APPLICATIONS,
        "listApplicationObjects": lambda args: pt_application_objects(),
        "getObjectDependents": lambda args: pt_dependents(args["object"]),
        "validateDesignObject": VALIDATION_CLEAN,
        "list_environments": {"environments": ["source", "target"]},
        "createPackage": lambda args: {"uuid": "pkg-new", "name": args["name"]},
        "addPackageObjects": {"success": True},
    }
    responses.update(overrides)
    return ScriptedHub(responses)


# --------------------------------------------------------------------------- #
# Payloads and reports
# --------------------------------------------------------------------------- #
def make_payload(
    comments: list[str] | str | None = None,
    *,
    objects: list[Any] | None = None,
    ticket_id: str = "APP-4242",
    summary: str | None = None,
    **metadata: Any,
) -> a.JiraWebhookPayload:
    meta: dict[str, Any] = {
        "target_env": "target",
        "application_name": "Project Tracker",
        "comments": comments if comments is not None else [],
    }
    if objects is not None:
        meta["appian_objects_to_package"] = objects
    meta.update(metadata)
    body: dict[str, Any] = {"ticket_id": ticket_id, "status": "Ready for Test", "metadata": meta}
    if summary is not None:
        body["summary"] = summary
    return a.JiraWebhookPayload.model_validate(body)


def make_report(**overrides: Any) -> a.RunReport:
    base: dict[str, Any] = dict(run_id="run-test", ticket_id="APP-4242",
                                jira_status="Ready for Test", target_env="target")
    base.update(overrides)
    return a.RunReport(**base)


def selected_seed(uuid: str, name: str, obj_type: str) -> dict[str, a.SelectedObject]:
    return {uuid: a.SelectedObject(uuid=uuid, name=name, type=obj_type, origin="seed", depth=0)}


def mutating_dev_calls(hub: ScriptedHub) -> list[str]:
    """Dev MCP tools in `hub.calls` that a dry run must never reach."""
    return [tool for server, tool, _ in hub.calls if server == a.DEV_MCP and not a.is_read_only_tool(tool)]
