"""Fixtures for the diff engine and change-summary tests.

`DiffWorld` extends the evidence `World` with the seven getters the diff engine
reads (`getInterface`, `getExpressionRule`, `getRecordType`, `getProcessModel`,
`getConstant`, `getIntegration`, `getWebApi`), in the shapes captured from the
live Dev MCP (docs/object-picking/spike-findings.md, section 2):

* Every getter takes an optional `version`; without one it returns the current
  definition (for a process model, the draft when there is one).
* An expression getter writes the body to `expressionFilePath` and returns that
  path. When the body is empty it writes NO file and returns NO
  `expressionFilePath` key.
* Empty keys are omitted (`relationships`, `titleExpression`).

The bodies below are real: PT_Dashboard v1 and v2, Project v5 and v6, the
PT_testtt process model and PT_interface1's empty first version.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import appian_webhook_server as a
from appian_mcp_client import McpToolError
from evidence_support import World, evidence_hub, pt_world
from picking_support import (
    CUSTOMER, PROJECT, PT_ARTIFACTS_FOLDER, PT_DASHBOARD, PT_INTERFACE1, PT_PROJECTLIST, PT_REV, PT_REVAN_TEST, PT_REVC,
    PT_TESTTT, pt_inventory,
)

EXPRESSION_GETTERS = {"getInterface", "getExpressionRule", "getWebApi"}
ALL_GETTERS = EXPRESSION_GETTERS | {"getRecordType", "getProcessModel", "getConstant", "getIntegration"}
CURRENT = "current"


class DiffWorld(World):
    """A `World` that can also serve definitions by version."""

    def __init__(self) -> None:
        super().__init__()
        self.bodies: dict[tuple[str, str], dict[str, Any]] = {}
        self.expressions: dict[tuple[str, str], str] = {}
        self.getter_calls: list[tuple[str, dict[str, Any]]] = []

    def define(self, uuid: str, token: str | None, data: dict[str, Any], expression: str | None = None) -> None:
        """Register the definition at `token` (None for the current/draft definition)."""
        key = (uuid, token or CURRENT)
        self.bodies[key] = data
        if expression is not None:
            self.expressions[key] = expression

    def getter(self, tool: str) -> Any:
        def handle(args: dict[str, Any]) -> dict[str, Any]:
            self.getter_calls.append((tool, dict(args)))
            key = (args["uuid"], args.get("version") or CURRENT)
            if key not in self.bodies:
                raise McpToolError(f"API error (HTTP 404): {key[0]} version {key[1]} not found", server=a.DEV_MCP, tool=tool)
            out = {**self.bodies[key], "versionId": args.get("version") or CURRENT}
            if tool in EXPRESSION_GETTERS and args.get("expressionFilePath"):
                body = self.expressions.get(key, "")
                if body:                                   # an empty body writes no file and returns no path
                    path = Path(args["expressionFilePath"])
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(body, encoding="utf-8")
                    out["expressionFilePath"] = str(path)
            return out

        return handle

    def handlers(self) -> dict[str, Any]:
        return {**super().handlers(), **{tool: self.getter(tool) for tool in ALL_GETTERS}}


def diff_hub(world: DiffWorld, **overrides: Any) -> Any:
    return evidence_hub(world, **overrides)


# --------------------------------------------------------------------------- #
# Real bodies
# --------------------------------------------------------------------------- #
def _dashboard(title: str) -> str:
    return (
        "a!localVariables(\n"
        "  a!headerContentLayout(\n"
        "    header: a!headerLayout(contents: {\n"
        "      a!richTextDisplayField(value: {\n"
        f'        a!richTextItem(\n          text: "{title}",\n          style: "STRONG"\n        )\n'
        "      })\n"
        "    }),\n"
        "    contents: { rule!PT_ProjectList() }\n"
        "  )\n"
        ")"
    )


DASHBOARD_V1 = _dashboard("Project Tracker Dashboard")
DASHBOARD_V2 = _dashboard("Project Tracker")
DASHBOARD_BODY = {"uuid": PT_DASHBOARD, "name": "PT_Dashboard", "inputs": []}

INTERFACE1_V2 = 'a!textField(label: "PT interface 1")'
INTERFACE1_V3 = "a!textField(label: ri!title, value: ri!subtitle)"
INTERFACE1_V3_INPUTS = [{"name": "title", "type": "Text", "multiple": False},
                        {"name": "subtitle", "type": "Text", "multiple": False}]
INTERFACE1_V1_BODY = {"uuid": PT_INTERFACE1, "name": "PT_interface1", "inputs": []}     # empty body: no file, no path

NAME_FIELD = "5d5679e7-ddc3-43ec-bb10-256e2a65166e"
CUSTOMER_ID_FIELD = "85e2084c-3523-4ae5-9fa1-76567a750a62"
CUSTOMER_REL = "1c4f72b8-b444-43df-af42-64e62fc3cc82"
REGION_FIELD = "0b0f7c1e-2f3e-4d6a-9d3b-6a1d6b7a9c10"


def project_fields(name: str = "name1") -> list[dict[str, Any]]:
    def f(uuid: str, field_name: str, ftype: str, label: str, **kw: Any) -> dict[str, Any]:
        return {"uuid": uuid, "fieldName": field_name, "fieldType": ftype, "displayName": label,
                "isPrimaryKey": False, "isUnique": False, **kw}

    return [
        f("067d4ad2-7017-4c24-8946-d2bbb1ba1d31", "id1", "INTEGER", "Id", isPrimaryKey=True, isUnique=True),
        f(NAME_FIELD, name, "TEXT", "Project Name"),
        f("b4888580-cb93-4940-b8c3-7d38570ed216", "status", "TEXT", "Status"),
        f("f9c055d9-e7f2-40fc-b6d9-3807045cf4d3", "budget", "DECIMAL", "Budget"),
        f("e90120ff-fbf3-41ba-9396-d4d0e2cb9a47", "startDate", "DATE", "Start Date"),
        f("4c13bc14-2d55-4fc9-9ebd-9a34d1e37744", "endDate", "DATE", "End Date"),
        f(CUSTOMER_ID_FIELD, "customerId", "INTEGER", "Customer Id"),
    ]


PROJECT_COLUMNS = [NAME_FIELD, "b4888580-cb93-4940-b8c3-7d38570ed216", "f9c055d9-e7f2-40fc-b6d9-3807045cf4d3",
                   "e90120ff-fbf3-41ba-9396-d4d0e2cb9a47"]
CUSTOMER_RELATIONSHIP = {
    "updateBehavior": "NON_CASCADING", "relationshipUuid": CUSTOMER_REL, "relationshipName": "customer",
    "sourceRecordTypeFieldUuid": CUSTOMER_ID_FIELD, "targetRecordTypeFieldUuid": "a9012e48-193b-4556-8b0b-432a717a0d3a",
    "targetRecordTypeUuid": CUSTOMER, "relationshipType": "MANY_TO_ONE",
}


def project_record_type(version: str) -> dict[str, Any]:
    """Project v5: field `name`, no relationships key. v6: `name1` plus the customer relationship."""
    base: dict[str, Any] = {
        "uuid": PROJECT, "name": "Project", "description": "A project delivered for a customer.",
        "pluralName": "Projects", "sourceType": "DATABASE", "tableName": "PROJECT", "dataSourceName": "jdbc/Appian",
        "hasRecordEvents": False, "hideNewsView": False, "hideRelatedActionsView": False,
        "listColumns": list(PROJECT_COLUMNS),
    }
    if version == "5":
        return {**base, "fields": project_fields("name")}
    return {**base, "fields": project_fields("name1"), "relationships": [dict(CUSTOMER_RELATIONSHIP)]}


# PT_testtt: the published 4.0 and the unpublished draft differ in a default and in the
# "Definition" input, which is a STRING that happens to contain `cons!PT_rev`.
PLUGIN_NODE = "com.foursailors.ruletools.fsSaveRule"
NODE_START = "11111111-aaaa-4aaa-8aaa-000000000001"
NODE_SAVE = "11111111-aaaa-4aaa-8aaa-000000000002"
NODE_SCRIPT = "11111111-aaaa-4aaa-8aaa-000000000003"
RULE_UUID_DEFAULT_OLD = "aaaaaaaa-0000-4000-8000-000000000001"
RULE_UUID_DEFAULT_NEW = "aaaaaaaa-0000-4000-8000-000000000002"


def testtt_process_model(*, draft: bool) -> dict[str, Any]:
    definition = '="a!save(cons!PT_rev, ""draft"")"' if draft else '="a!save(cons!PT_rev)"'
    return {
        "uuid": PT_TESTTT, "name": "PT_testtt", "description": None,
        "processVariables": [
            {"name": "ruleUuid", "type": "Text", "isParameter": True, "isRequired": False,
             "value": RULE_UUID_DEFAULT_NEW if draft else RULE_UUID_DEFAULT_OLD},
            {"name": "folder", "type": "Text", "isParameter": False, "value": "=cons!PT_ARTIFACTS_FOLDER"},
        ],
        "nodes": [
            {"uuid": NODE_START, "type": "core.0", "name": {"en_US": "Start Node"}, "data": {}},
            {"uuid": NODE_SAVE, "type": PLUGIN_NODE, "name": {"en_US": "Save Rule"},
             "data": {"inputs": [{"name": "Definition", "expression": definition}],
                      "customOutputs": [{"target": "saved", "expression": "=true"}]}},
            {"uuid": NODE_SCRIPT, "type": "core.16", "name": {"en_US": "Script Task"},
             "data": {"inputs": [{"name": "Folder", "expression": "=cons!PT_ARTIFACTS_FOLDER"}]}},
        ],
    }


def constant_body(value: str, *, name: str = "PT_rev", type_: str = "Text") -> dict[str, Any]:
    return {"uuid": PT_REV, "name": name, "type": type_, "multiple": False, "value": value}


INTEGRATION = "0226b39c-98bc-4d3c-91eb-6a2ff94569c9"


def integration_body(relative_path: str | None) -> dict[str, Any]:
    return {"uuid": INTEGRATION, "name": "S_Get_Interfaces", "properties": {"relativePath": relative_path, "method": "GET"},
            "inputs": [], "schema": {"static": True}}


def diff_world() -> DiffWorld:
    """Project Tracker (with histories) plus the real definitions above."""
    base = pt_world()
    world = DiffWorld()
    world.objects = base.objects
    world.cdts = base.cdts
    world.define(PT_DASHBOARD, "1", DASHBOARD_BODY, DASHBOARD_V1)
    world.define(PT_DASHBOARD, "2", DASHBOARD_BODY, DASHBOARD_V2)
    world.define(PT_DASHBOARD, None, DASHBOARD_BODY, DASHBOARD_V2)
    world.define(PT_INTERFACE1, "1", INTERFACE1_V1_BODY)                                   # empty body
    world.define(PT_INTERFACE1, "2", INTERFACE1_V1_BODY, INTERFACE1_V2)
    world.define(PT_INTERFACE1, "3", {**INTERFACE1_V1_BODY, "inputs": INTERFACE1_V3_INPUTS}, INTERFACE1_V3)
    world.define(PT_INTERFACE1, None, {**INTERFACE1_V1_BODY, "inputs": INTERFACE1_V3_INPUTS}, INTERFACE1_V3)
    for version in ("5", "6"):
        world.define(PROJECT, version, project_record_type(version))
    world.define(PROJECT, None, project_record_type("6"))
    for token in ("1.0", "2.0", "3.0", "4.0"):
        world.define(PT_TESTTT, token, testtt_process_model(draft=False))
    world.define(PT_TESTTT, None, testtt_process_model(draft=True))
    world.define(PT_REV, "1", constant_body("one"))
    for n in range(1, 7):                                                                  # PT_revc: six saves
        world.define(PT_REVC, str(n), {"uuid": PT_REVC, "name": "PT_revc", "inputs": []}, f'"revc version {n}"')
    world.define(PT_REVC, None, {"uuid": PT_REVC, "name": "PT_revc", "inputs": []}, '"revc version 6"')
    for token in ("1.0", "2.0"):
        world.define(PT_REVAN_TEST, token, {"uuid": PT_REVAN_TEST, "name": "PT_revan_test", "processVariables": [],
                                            "nodes": [{"uuid": "33333333-aaaa-4aaa-8aaa-000000000001", "type": "core.0",
                                                       "name": {"en_US": "Start"}, "data": {}}]})
    return world


def inventory() -> dict[str, dict[str, Any]]:
    return pt_inventory()


__all__ = [
    "CUSTOMER_REL", "DASHBOARD_V1", "DASHBOARD_V2", "DiffWorld", "INTEGRATION", "NAME_FIELD", "PLUGIN_NODE",
    "REGION_FIELD", "constant_body", "diff_hub", "diff_world", "integration_body", "inventory",
    "project_fields", "project_record_type", "testtt_process_model",
    "PT_ARTIFACTS_FOLDER", "PT_PROJECTLIST",
]
