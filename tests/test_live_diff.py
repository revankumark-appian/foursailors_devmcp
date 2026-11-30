"""Live, read-only check of the diff engine against the real Dev MCP.

Opt-in: set DEVMCP_CONTRACT_CHECK=1. It only calls getters (`getInterface`,
`getRecordType`, `getProcessModel`, `getIntegration`), refuses any other tool,
and uses versions that are already saved, so the answers do not change:

* PT_Dashboard v1 -> v2 (title text)
* Project v5 -> v6 (a field rename and a new relationship)
* PT_testtt: published 4.0 against the current draft (a string that contains `cons!PT_rev`)
* S_Get_Interfaces v1 -> v2 (an integration property set)

Nothing is created, changed, exported or inspected.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

import pytest

from evidence_support import EvidenceContext
from picker_diff import DefinitionFetcher, summarize_versions

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

READ_ONLY_TOOLS = {"getInterface", "getRecordType", "getProcessModel", "getIntegration"}

PT_DASHBOARD = "_a-0000f098-a220-8000-9ba8-011c48011c48_8347"
PROJECT = "bb89681e-bbb8-4ca2-bb16-0b621363761b"
PT_TESTTT = "0002f0c2-4bc7-8000-f9e7-7f0000014e7a"
S_GET_INTERFACES = "0226b39c-98bc-4d3c-91eb-6a2ff94569c9"
NAME_FIELD = "5d5679e7-ddc3-43ec-bb10-256e2a65166e"


@pytest.fixture
async def live(tmp_path):
    if os.getenv("DEVMCP_CONTRACT_CHECK") != "1":
        pytest.skip("opt-in: set DEVMCP_CONTRACT_CHECK=1 to run read-only diffs against the live Dev MCP")
    from appian_mcp_client import McpHub, load_mcp_configs

    configs = load_mcp_configs(workspace_root=ROOT)
    name = "appian-devmcp"
    if name not in configs:
        pytest.skip(f"{name!r} is not defined in mcp.json")
    hub = McpHub({name: configs[name]})
    errors = await hub.start([name])
    if errors.get(name):
        await hub.stop()
        pytest.skip(f"could not connect to {name}: {errors[name]}")
    calls: list[str] = []

    async def call(tool: str, args: dict[str, Any]) -> Any:
        assert tool in READ_ONLY_TOOLS, f"the live diff test may only read definitions, not call {tool}"
        calls.append(tool)
        return await hub.call(name, tool, args)

    try:
        yield DefinitionFetcher(EvidenceContext(call), tmp_path / "run"), calls
    finally:
        await hub.stop()


async def diff(fetcher, obj_type, uuid, name, old, new):
    return await summarize_versions(fetcher, obj_type=obj_type, uuid=uuid, name=name,
                                    old_token=old, new_token=new, inventory={})


async def test_live_dashboard_v1_to_v2(live):
    fetcher, _ = live
    s = await diff(fetcher, "INTERFACE", PT_DASHBOARD, "PT_Dashboard", "1", "2")
    assert s.status == "ok", s.summary_text
    assert "Project Tracker" in s.added_terms and "Project Tracker Dashboard" in s.removed_terms
    assert not s.is_breaking


async def test_live_project_v5_to_v6(live):
    fetcher, _ = live
    s = await diff(fetcher, "RECORD_TYPE", PROJECT, "Project", "5", "6")
    assert s.status == "ok", s.summary_text
    assert {"uuid": NAME_FIELD, "from": "name", "to": "name1"} in s.details["fields"]["renamed"]
    assert [r["name"] for r in s.details["relationships"]["added"]] == ["customer"]
    assert not s.is_breaking


async def test_live_process_model_string_literal_is_not_a_reference(live):
    fetcher, _ = live
    s = await diff(fetcher, "PROCESS_MODEL", PT_TESTTT, "PT_testtt", "4.0", None)
    assert s.status == "ok", s.summary_text
    assert "PT_rev" not in {r["name"] for r in s.referenced_identifiers}


async def test_live_integration_v1_to_v2(live):
    fetcher, _ = live
    s = await diff(fetcher, "INTEGRATION", S_GET_INTERFACES, "S_Get_Interfaces", "1", "2")
    assert s.status == "ok", s.summary_text
    assert "properties.relativePath" in s.details["config"]["added"]
    assert not any(k.startswith("schema") for k in s.details["config"]["added"])


async def test_live_only_read_tools_were_called(live):
    fetcher, calls = live
    await diff(fetcher, "INTERFACE", PT_DASHBOARD, "PT_Dashboard", "1", "2")
    assert set(calls) == {"getInterface"}
