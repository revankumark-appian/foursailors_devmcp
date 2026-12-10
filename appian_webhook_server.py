"""FastAPI orchestrator: Jira webhook -> Appian packaging workflow over MCP.

The workflow this models
-----------------------
A Jira ticket does not list everything that needs to ship. It names the
application and one or two objects a developer touched. Deciding the real
contents of the deployment package is the orchestrator's job, and it does that
by asking Appian what else references those objects.

POST /webhook/jira
  -> strict Pydantic validation of the Jira payload
  -> ignore unless `status` is "ready for test"
  -> run the packaging workflow:

       Step 1  read the ticket: application name + seed object names
       Step 2  resolve the application and load its object inventory
       Step 3  resolve each seed name/UUID to a real Appian object
       Step 4  EXPAND: walk `getObjectDependents` to pick up everything in the
               same application that references a seed (impact analysis), so a
               record-type change also ships the interfaces that read it
       Step 5  validate the selected set with `validateDesignObject`
       Step 6  `createPackage` named from `ticket_id`, then `addPackageObjects`
       Step 7  sanity-check `metadata.target_env` against the Deployment MCP

Only the dependents direction is available: the Dev MCP exposes
`getObjectDependents` ("what references this") but no precedents tool, so the
expansion grows toward consumers, not dependencies. That matches the common
release case - change a record type, ship what reads it.

By default the workflow runs detached and the endpoint answers 202 with a
`run_id` to poll. Pass `?sync=true` to run it inline and get the precise
terminal status code in the same response. Pass `?dry_run=true` to run steps
1-5 and 7 but skip step 6: the run reports what it would package, and only
read-only Dev MCP tools (get*, list*, validate*) can be called.

Run it with:
    uv run uvicorn appian_webhook_server:app --port 8000 --loop asyncio
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import uuid as uuid_lib
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Security, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_serializer, model_validator

from pathlib import Path

from dataclasses import replace as dc_replace

from console_config import (
    ConfigError,
    ConsoleConfig,
    ConsoleConfigStore,
    Environment,
    check_api_version,
    check_env_name,
    env_var_names,
    managed_var_names,
    normalize_domain as normalize_env_domain,
)
from console_views import slim_detail, slim_summary
from appian_mcp_client import (
    McpError,
    McpHub,
    McpTimeoutError,
    McpToolError,
    McpUnavailableError,
    McpUnexpectedResponseError,
    require_dict,
)
from picker_evidence import (
    EvidenceConfig,
    EvidenceContext,
    attribute_changes,
    compare_with_picks,
    discover_pending,
    map_developers,
    parse_ts,
    take_snapshot,
)
from picker_diff import summarize_changes
from picker_graph import GraphRules, PrecedentCapExceeded, build_v2_plan
from picker_intent import IntentConfig, match_intent
from picker_deploy import find_drift, package_objects, read_tokens, verified_rows
from picker_ledger import ClaimConflictError, Ledger
from picker_tiers import TierConfig, build_proposal


def _load_dotenv(path: Path) -> None:
    """Load KEY=VALUE lines from a .env file into os.environ.

    Dependency-free and deliberately minimal. A variable already present in the
    real environment is left untouched, so an explicit `VAR=... uv run ...`
    override always wins over the file.
    """
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(Path(__file__).resolve().parent / ".env")

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)-8s %(name)s | %(message)s",
)
log = logging.getLogger("appian.orchestrator")

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
TRIGGER_STATUS = os.getenv("TRIGGER_STATUS", "ready for test")
DEV_MCP = os.getenv("DEV_MCP_SERVER", "appian-devmcp")
DEPLOY_MCP = os.getenv("DEPLOY_MCP_SERVER", "appian-deployment")

# Application used when the ticket names none. Defaults to "Project Tracker".
DEFAULT_APP_UUID = os.getenv("APPIAN_DEFAULT_APP_UUID", "_a-0000f098-a220-8000-9ba8-011c48011c48_8278")

PACKAGE_NAME_TEMPLATE = os.getenv("PACKAGE_NAME_TEMPLATE", "{ticket_id} Auto Package")
FAIL_ON_VALIDATION_ERRORS = os.getenv("FAIL_ON_VALIDATION_ERRORS", "true").lower() in {"1", "true", "yes"}
# Shared secret, required as X-Webhook-Token on EVERY route once set (see require_token).
WEBHOOK_TOKEN = (os.getenv("JIRA_WEBHOOK_TOKEN") or "").strip() or None
# The orchestrator is reachable from outside this machine (a tunnel): refuse to start without a token, and
# switch off the OpenAPI docs, which no route dependency protects.
PUBLIC_MODE = os.getenv("PUBLIC_MODE", "false").lower() in {"1", "true", "yes"}
AUTOSTART_MCP = os.getenv("MCP_AUTOSTART", "true").lower() in {"1", "true", "yes"}

DEFAULT_EXPANSION_DEPTH = int(os.getenv("EXPANSION_DEPTH", "1"))
DEFAULT_MAX_OBJECTS = int(os.getenv("MAX_PACKAGE_OBJECTS", "40"))

# Change evidence (plan v2.1, Phase 2). SHADOW MODE: with PICKER_V2_EVIDENCE on,
# the run computes what is pending and who made each change, next to today's
# picking, and records it. It never changes which objects are picked.
PICKER_V2_EVIDENCE = os.getenv("PICKER_V2_EVIDENCE", "false").lower() in {"1", "true", "yes"}

# PICKER_MODE (Phase 5a): `off` is legacy picking, exactly as before (the default);
# `shadow` adds the v2 evidence next to today's picks and never changes them (the same as
# PICKER_V2_EVIDENCE=true, which stays as an alias); `v2` lets v2 decide the picks, and in
# this version only as a dry run (a real run needs the claims of Phase 5b).
PICKER_MODES = ("off", "shadow", "v2")


def _read_picker_mode(raw: str | None) -> str | None:
    if raw is None or not raw.strip():
        return None
    value = raw.strip().lower()
    if value not in PICKER_MODES:
        raise ValueError(f"PICKER_MODE must be one of {', '.join(PICKER_MODES)}, not {raw!r}")
    return value


PICKER_MODE: str | None = _read_picker_mode(os.getenv("PICKER_MODE"))


def picker_mode() -> str:
    """The effective mode. An explicit PICKER_MODE wins; otherwise PICKER_V2_EVIDENCE means `shadow`."""
    if PICKER_MODE is not None:
        return PICKER_MODE
    return "shadow" if PICKER_V2_EVIDENCE else "off"


# Objects whose name matches one of these (comma-separated, case-insensitive patterns) are
# test or scratch objects and are excluded from a v2 proposal.
TIER_CONFIG = TierConfig.from_env()
IN_PROGRESS_STATUS = os.getenv("IN_PROGRESS_STATUS", "in progress")
PICKER_DB_PATH = os.getenv("PICKER_DB_PATH") or str(Path(__file__).resolve().parent / "state" / "picker.db")
# JIRA_TO_APPIAN_USERS, JIRA_USER_ID_FORMAT, WORK_WINDOW_BUFFER_MINUTES,
# PICKER_BASELINE_ISO and PICKER_SYSTEM_ACCOUNTS are read by EvidenceConfig.
EVIDENCE_CONFIG = EvidenceConfig.from_env()
# Release Console: the user mapping and the deployment environments live in this file once it exists (seeded on
# first start from JIRA_TO_APPIAN_USERS / JIRA_USER_ID_FORMAT and the Deployment MCP env block in mcp.json),
# and from then on win over those settings. Holds API keys: git-ignored under state/, never returned.
CONSOLE_CONFIG_PATH = os.getenv("CONSOLE_CONFIG_PATH") or str(Path(__file__).resolve().parent / "state" / "console_config.json")
# Phase 3 (shadow): change summaries and the intent matcher. PICKER_TMP_DIR is
# where per-run temp dirs for expression files go (system temp when unset);
# TEXT_MATCH_THRESHOLD, TEXT_MATCH_STRONG_THRESHOLD and PICKER_SYNONYMS_FILE
# are read by IntentConfig.
PICKER_TMP_DIR = os.getenv("PICKER_TMP_DIR") or None
PICKER_SUMMARY_MAX_OBJECTS = int(os.getenv("PICKER_SUMMARY_MAX_OBJECTS", "25"))

# Deployment (source -> target promotion via the Deployment MCP).
# The labels must match the environment names the Deployment MCP exposes
# (APPIAN_<ENV>_DOMAIN in mcp.json -> lowercased name).
SOURCE_ENV = os.getenv("DEPLOY_SOURCE_ENV", "source")
TARGET_ENV = os.getenv("DEPLOY_TARGET_ENV", "target")
DEPLOY_MAX_FIX_ITERATIONS = int(os.getenv("DEPLOY_MAX_FIX_ITERATIONS", "3"))
DEPLOY_POLL_INTERVAL = int(os.getenv("DEPLOY_POLL_INTERVAL", "5"))
DEPLOY_POLL_TIMEOUT = int(os.getenv("DEPLOY_POLL_TIMEOUT", "600"))

# Tools tried, in order, to discover an object's type from a bare UUID.
TYPE_PROBES: tuple[tuple[str, str], ...] = (
    ("RECORD_TYPE", "getRecordType"),
    ("INTERFACE", "getInterface"),
    ("PROCESS_MODEL", "getProcessModel"),
    ("EXPRESSION_RULE", "getExpressionRule"),
    ("CONSTANT", "getConstant"),
)

PACKAGE_OBJECT_TYPES = {
    "RECORD_TYPE", "INTERFACE", "EXPRESSION_RULE", "PROCESS_MODEL", "SITE", "PORTAL",
    "CONSTANT", "DATA_TYPE", "GROUP", "WEB_API", "CONNECTED_SYSTEM", "INTEGRATION",
    "FOLDER", "DOCUMENT", "DATA_STORE", "DECISION",
}

# Types never worth pulling into a package automatically. The application object
# itself shows up as a dependent of everything it contains.
EXPANSION_TYPE_BLOCKLIST = {"APPLICATION", "FOLDER", "GROUP", "KNOWLEDGE_CENTER"}

# listApplicationObjects response keys -> package object types.
APP_INVENTORY_KEYS = {
    "recordTypes": "RECORD_TYPE",
    "interfaces": "INTERFACE",
    "expressionRules": "EXPRESSION_RULE",
    "processModels": "PROCESS_MODEL",
    "constants": "CONSTANT",
    "sites": "SITE",
    "portals": "PORTAL",
    "webApis": "WEB_API",
    "connectedSystems": "CONNECTED_SYSTEM",
    "integrations": "INTEGRATION",
    "dataStores": "DATA_STORE",
    "customDataTypes": "DATA_TYPE",
    "documents": "DOCUMENT",
}

# listApplicationObjects inlines at most 100 objects per type. Above that it
# returns `{truncated: true, total, message}` for the bucket instead of `items`,
# and these type-specific tools page the full list with limit/offset. The
# mapping mirrors the Dev MCP's own referral table (tools/objects.py).
APP_INVENTORY_LIST_TOOLS = {
    "recordTypes": "listRecordTypes",
    "interfaces": "listInterfaces",
    "expressionRules": "listExpressionRules",
    "processModels": "listProcessModels",
    "constants": "listConstants",
    "sites": "listSites",
    "portals": "listPortals",
    "webApis": "listWebApis",
    "connectedSystems": "listConnectedSystems",
    "integrations": "listIntegrations",
    "dataStores": "listApplicationDataStores",
    "customDataTypes": "listApplicationCustomDataTypes",
    "documents": "listDocuments",
}
INVENTORY_PAGE_SIZE = max(1, int(os.getenv("INVENTORY_PAGE_SIZE", "100")))
_INVENTORY_MAX_PAGES = 500  # 50,000 objects of one type at the default page size

# A dry run may only call MCP tools whose names start with one of these (both
# the Dev MCP's camelCase and the Deployment MCP's snake_case names). Everything
# else (create*, add*, update*, delete*, remove*, test*, export_*, ...) changes
# Appian or runs code there, and is refused before it reaches the hub.
DRY_RUN_ALLOWED_PREFIXES = ("get", "list", "validate")

# Custom data types are in the inventory (so expansion and the deploy auto-fix
# can match them by identifier) but are never matched by name or prose unless
# the ticket pins the type. CDT names routinely mirror record types (PT_Project
# backs Project), and adding a CDT to a package by qualified name is not yet
# verified live (plan section 10). Name and text matching therefore behave
# exactly as they did before CDTs entered the inventory.
NAME_MATCH_EXCLUDED_TYPES = frozenset({"DATA_TYPE"})

TYPE_ALIASES = {
    "RECORDTYPE": "RECORD_TYPE",
    "RECORDTYPEID": "RECORD_TYPE",
    "PROCESSMODEL": "PROCESS_MODEL",
    "EXPRESSIONRULE": "EXPRESSION_RULE",
    "RULE": "EXPRESSION_RULE",
    "FREEFORMRULE": "EXPRESSION_RULE",
    "WEBAPI": "WEB_API",
    "CONNECTEDSYSTEM": "CONNECTED_SYSTEM",
    "DATASTORE": "DATA_STORE",
    "DATATYPE": "DATA_TYPE",
    "CUSTOMDATATYPE": "DATA_TYPE",
    "QUERYRULE": "EXPRESSION_RULE",
    "DASHBOARD": "INTERFACE",
}

_NOT_FOUND_HINTS = ("not found", "does not exist", "no such", "404", "could not be found", "unknown object")


def normalize_object_type(raw: str | None) -> str | None:
    """Map whatever Appian called a type onto a package object type."""
    if not raw:
        return None
    text = str(raw)
    if "}" in text:  # strip a QName namespace, e.g. {http://...}ProcessModel
        text = text.rsplit("}", 1)[1]
    squashed = re.sub(r"[^A-Za-z0-9]", "", text).upper()
    if squashed in TYPE_ALIASES:
        return TYPE_ALIASES[squashed]
    underscored = re.sub(r"[\s\-]+", "_", text.strip()).upper()
    if underscored in PACKAGE_OBJECT_TYPES:
        return underscored
    snake = re.sub(r"(?<!^)(?=[A-Z])", "_", text.strip()).upper()
    return snake if snake in PACKAGE_OBJECT_TYPES else None


def raw_type_token(raw: str | None) -> str:
    """Uppercase bare type token, used for blocklist checks before normalizing."""
    if not raw:
        return ""
    text = str(raw)
    if "}" in text:
        text = text.rsplit("}", 1)[1]
    return re.sub(r"[\s\-]+", "_", text.strip()).upper()


def _looks_like_identifier(value: str) -> bool:
    """True when the string looks like an Appian identifier rather than a display name.

    Covers plain and prefixed UUIDs, and the `{namespace}Name` qualified name
    that identifies a custom data type (CDTs have no UUID).
    """
    v = value.strip()
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", v):
        return True
    if re.fullmatch(r"\{[^{}\s]+\}[^{}\s]+", v):
        return True
    return bool(re.fullmatch(r"_[a-z]-[0-9a-zA-Z_\-]+", v))


def _is_not_found(exc: BaseException) -> bool:
    message = str(exc).lower()
    return any(hint in message for hint in _NOT_FOUND_HINTS)


def _localized(value: Any) -> str | None:
    """Appian returns some names as {locale: text}; take the first value."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        first = next(iter(value.values()), None)
        return first if isinstance(first, str) else None
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


_ledgers: dict[tuple[str, bool], Ledger] = {}


def get_ledger(*, readonly: bool) -> Ledger:
    """The picker ledger at PICKER_DB_PATH, created on first writable use.

    Dry runs ask for `readonly=True`: SQLite itself then refuses any write, and
    a ledger file that does not exist yet is not created.
    """
    key = (PICKER_DB_PATH, readonly)
    if key not in _ledgers:
        _ledgers[key] = Ledger(PICKER_DB_PATH, readonly=readonly)
    return _ledgers[key]


def normalize_env_names(envs: Any) -> list[str]:
    """Extract environment names from a Deployment MCP `list_environments` result.

    The tool returns either a dict like `{"environments": ["source", "target"]}`
    or, defensively, a bare list. Anything else yields an empty list.
    """
    if isinstance(envs, dict):
        envs = envs.get("environments", [])
    return [str(n) for n in envs] if isinstance(envs, list) else []


def require_environment_names(envs: Any) -> list[str]:
    """Environment names from a `list_environments` answer, or a clear MCP error.

    The lenient `normalize_env_names` turns plain text or an empty answer into
    an empty list, which then surfaces as a misleading "unknown target_env".
    This raises McpUnexpectedResponseError instead, naming what came back.
    """
    tool = "list_environments"
    if isinstance(envs, str):
        raise McpUnexpectedResponseError(
            f"{tool} returned text instead of an environment list: {envs.strip()[:300] or 'empty text'}",
            tool=tool, body=envs,
        )
    if not isinstance(envs, (dict, list)):
        raise McpUnexpectedResponseError(
            f"{tool} returned {type(envs).__name__} instead of an environment list", tool=tool, body=envs
        )
    names = normalize_env_names(envs)
    if not names:
        raise McpUnexpectedResponseError(
            f"{tool} returned no environments; check the APPIAN_<ENV>_DOMAIN settings of the Deployment MCP "
            f"in mcp.json",
            tool=tool, body=envs,
        )
    return names


async def resolve_ledger_env(
    call: Callable[[str, str, dict[str, Any]], Awaitable[Any]], target_env: str
) -> tuple[str, str | None]:
    """The environment a ticket's changes are measured against: its baseline and its shipped history.

    A deploy records what shipped under the environment it went to (a Deployment MCP environment, e.g.
    `target`). A ticket whose `target_env` is not one of those (the board's old default `default`, a typo)
    or is the source environment would be measured against an empty history, so versions that already
    shipped would look pending again. Such a ticket is measured against `DEPLOY_TARGET_ENV` instead.

    Returns `(env, note)`; `note` explains a substitution and is None when the ticket's value is used.
    When the Deployment MCP cannot be asked, the ticket's value is used unchanged, as before.
    """
    try:
        names = require_environment_names(await call(DEPLOY_MCP, "list_environments", {}))
    except DryRunViolation:
        raise  # a guard trip is a bug, never an "unavailable" deployment MCP
    except Exception as exc:  # noqa: BLE001 - unknown environments: keep the ticket's value
        log.debug("list_environments unavailable while resolving the ledger env: %s", exc)
        return target_env, None
    exact = next((n for n in names if n.casefold() == target_env.casefold()), None)
    if exact and exact.casefold() != SOURCE_ENV.casefold():
        return exact, None
    fallback = next((n for n in names if n.casefold() == TARGET_ENV.casefold()), None)
    if fallback is None:
        return target_env, None
    why = "is the source environment" if exact else "is not a deployment environment"
    return fallback, (f"target_env {target_env!r} {why}; shipped history and baseline are tracked against "
                      f"{fallback!r} (DEPLOY_TARGET_ENV), where deploys record what shipped")


# --------------------------------------------------------------------------- #
# Application inventory
# --------------------------------------------------------------------------- #
DevCall = Callable[[str, dict[str, Any]], Awaitable[Any]]


def inventory_key(item: dict[str, Any]) -> str | None:
    """The identifier an inventory item is keyed by, or None to skip it.

    Most objects carry a `uuid`. Custom data types carry none: their identity is
    the qualified name in `typeReference` (`{namespace}Name`), which is also what
    getObjectDependents and listObjects use for them. A `?list` entry is the
    array form of a type, never a separate object, so it is skipped.
    """
    key = item.get("uuid") or item.get("typeReference")
    if not key:
        return None
    key = str(key)
    if key.endswith("?list"):
        return None
    return key


async def _page_inventory_bucket(
    call: DevCall, app_uuid: str, bucket_key: str, total: Any
) -> tuple[list[Any], str | None]:
    """Page one truncated bucket with its type-specific list tool.

    Returns (items, problem). `problem` is None only when every object the
    server reported was collected.
    """
    tool = APP_INVENTORY_LIST_TOOLS.get(bucket_key)
    if tool is None:
        return [], f"{bucket_key} is truncated and has no paging tool"
    expected = total if isinstance(total, int) else None
    items: list[Any] = []
    offset = 0
    for _ in range(_INVENTORY_MAX_PAGES):
        try:
            page = await call(tool, {"appUuid": app_uuid, "limit": INVENTORY_PAGE_SIZE, "offset": offset})
        except (McpUnavailableError, McpTimeoutError):
            raise  # the server is gone or stuck; that is not an inventory problem
        except McpError as exc:
            return items, f"{tool} failed at offset {offset}: {exc}"
        rows = page.get("items") if isinstance(page, dict) else None
        if not isinstance(rows, list):
            return items, f"{tool} returned no items list at offset {offset}"
        if isinstance(page, dict) and isinstance(page.get("total"), int):
            expected = page["total"]
        items.extend(rows)
        offset += len(rows)
        if not rows:
            break
        # With a total, stop once it is reached. Without one, a short page could
        # just be a server-side cap below our page size, so only an empty page
        # proves the end.
        if expected is not None and offset >= expected:
            break
    else:
        return items, f"{tool} did not finish within {_INVENTORY_MAX_PAGES} pages"
    if expected is not None and len(items) < expected:
        return items, f"{tool} returned {len(items)} of {expected} objects"
    return items, None


async def load_app_inventory(
    call: DevCall, app_uuid: str, descriptions: dict[str, str] | None = None
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Build `identifier -> {name, type}` for every packageable object in an app.

    Shared by packaging and the deploy auto-fix so both see the same fence.
    Returns (inventory, issues). `issues` lists every bucket the response shows
    was not loaded completely: a truncated type that could not be paged in
    full, or a bucket whose `total` exceeds its items.

    Limit: the Dev MCP reports a failed listing for one type as an empty bucket
    (`{total: 0, items: []}`), which cannot be told apart from an application
    that has none of that type. The contract check (plan 8.6) covers that.
    """
    listing = await call(
        "listApplicationObjects",
        {"appUuid": app_uuid, "objectTypes": list(APP_INVENTORY_KEYS)},
    )
    inventory: dict[str, dict[str, Any]] = {}
    issues: list[dict[str, Any]] = []
    if not isinstance(listing, dict):
        issues.append({"bucket": "*", "problem": f"listApplicationObjects returned {type(listing).__name__}"})
        return inventory, issues

    for bucket_key, obj_type in APP_INVENTORY_KEYS.items():
        bucket = listing.get(bucket_key)
        if not isinstance(bucket, dict):
            continue  # the application has none of this type
        total = bucket.get("total")
        if bucket.get("truncated"):
            items, problem = await _page_inventory_bucket(call, app_uuid, bucket_key, total)
            if problem:
                issues.append({"bucket": bucket_key, "problem": problem, "total": total})
        else:
            items = bucket.get("items") or []
            if isinstance(total, int) and len(items) < total:
                issues.append({
                    "bucket": bucket_key,
                    "problem": f"reported {total} objects but returned {len(items)}",
                    "total": total,
                })
        for item in items:
            if not isinstance(item, dict):
                continue
            ident = inventory_key(item)
            if ident is None:
                continue
            entry: dict[str, Any] = {"name": _localized(item.get("name")), "type": obj_type}
            if obj_type == "DATA_TYPE" and item.get("typeReference"):
                entry["typeReference"] = str(item["typeReference"])
            inventory[ident] = entry
            # Optional out-param: descriptions feed the shadow-mode intent matcher.
            # They stay out of the inventory entries so existing consumers are unchanged.
            desc = item.get("description")
            if descriptions is not None and isinstance(desc, str) and desc.strip():
                descriptions[ident] = desc.strip()
    return inventory, issues


# --------------------------------------------------------------------------- #
# Inferring objects from the ticket text
# --------------------------------------------------------------------------- #
# Most tickets name no objects at all - the developer just describes what they
# changed. These helpers match that prose against the application's own object
# inventory, so "changed the project recordtype" finds the Project record type.
#
# The matching is deliberately deterministic rather than model-based: it has to
# be explainable (every match reports the words that produced it) and it must
# never invent an object, since a confidently wrong package is worse than a
# refusal.

# Splits an Appian object name into words, keeping ALLCAPS runs intact:
#   PT_ProjectList      -> PT, Project, List
#   PT_ARTIFACTS_FOLDER -> PT, ARTIFACTS, FOLDER
#   PT Create Task      -> PT, Create, Task
IDENT_SPLIT_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+|\d+")

# Words that signal an object TYPE. Used only to break ties and to flag a
# mismatch - the type is optional, so a hint is never required for a match.
# Deliberately excludes name-like words ("dashboard", "grid") that belong to
# real object names in this application.
TYPE_HINT_WORDS: dict[str, str] = {
    "recordtype": "RECORD_TYPE",
    "record type": "RECORD_TYPE",
    "record types": "RECORD_TYPE",
    "processmodel": "PROCESS_MODEL",
    "process model": "PROCESS_MODEL",
    "process models": "PROCESS_MODEL",
    "pm": "PROCESS_MODEL",
    "interface": "INTERFACE",
    "expression rule": "EXPRESSION_RULE",
    "constant": "CONSTANT",
    "integration": "INTEGRATION",
    "web api": "WEB_API",
    "data store": "DATA_STORE",
    "site": "SITE",
    "portal": "PORTAL",
}

# Tokens too generic to identify an object on their own.
_NOISE_TOKENS = {"the", "a", "an", "of", "and", "for", "to", "in", "on", "pt"}

# Shortest shared prefix that counts two words as the same word.
_MIN_PREFIX = 4


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    i = 0
    while i < limit and a[i] == b[i]:
        i += 1
    return i


def tokens_match(name_token: str, text_token: str) -> bool:
    """Whether a word from an object name and a word from the ticket agree.

    Compared by shared prefix rather than by stemming. Suffix stripping kept
    over-trimming - 'creation' became 'cre' while 'create' became 'creat', so
    the two never met. A shared prefix handles create/creation, project/projects
    and list/listing without needing to know any grammar, and short words still
    have to match exactly so 'task' does not catch 'taste'.
    """
    if name_token == text_token:
        return True
    return _common_prefix_len(name_token, text_token) >= _MIN_PREFIX


def name_variants(name: str) -> list[list[str]]:
    """Token variants of an object name, most specific first.

    An object matches if the text covers *all* tokens of any one variant. The
    variant without the application prefix exists because nobody writes
    "PT_Dashboard" in a ticket - they write "the dashboard".
    """
    words = IDENT_SPLIT_RE.findall(name)
    if not words:
        return []
    variants: list[list[str]] = [words]
    # Drop a short all-caps leading token: the application prefix.
    if len(words) > 1 and len(words[0]) <= 3 and words[0].isupper():
        variants.append(words[1:])
    seen: set[tuple[str, ...]] = set()
    unique: list[list[str]] = []
    for variant in variants:
        key = tuple(w.lower() for w in variant)
        if key not in seen:
            seen.add(key)
            unique.append(variant)
    return unique


def _is_distinctive_name(name: str) -> bool:
    """True when the name could not show up in prose by accident.

    "PT_Dashboard" and "PT Create Task" are unmistakable. "Project" is an
    ordinary English word, so finding it in the text proves nothing on its own
    and has to go through token matching like everything else.
    """
    return bool(re.search(r"[^A-Za-z0-9]", name.strip())) or len(IDENT_SPLIT_RE.findall(name)) > 1


def detect_type_hints(text: str) -> set[str]:
    """Object types the ticket text explicitly mentions."""
    lowered = re.sub(r"[^a-z0-9]+", " ", text.lower())
    padded = f" {lowered} "
    hits: set[str] = set()
    for phrase, obj_type in TYPE_HINT_WORDS.items():
        if f" {phrase} " in padded:
            hits.add(obj_type)
    return hits


class InferenceMatch(BaseModel):
    """One object the orchestrator believes the ticket is talking about."""

    uuid: str
    name: str
    type: str
    confidence: Literal["exact", "high", "medium", "low"]
    evidence: str


def infer_objects_from_text(
    text: str, inventory: dict[str, dict[str, Any]]
) -> tuple[list[InferenceMatch], list[InferenceMatch]]:
    """Match ticket prose against the application inventory.

    Returns (accepted, rejected). A candidate is accepted when the text covers
    every token of one of its name variants. Rejected candidates are returned
    too, so the run report can explain what was considered and dropped.
    Types in NAME_MATCH_EXCLUDED_TYPES are never candidates.
    """
    if not text.strip():
        return [], []
    inventory = {u: m for u, m in inventory.items() if m.get("type") not in NAME_MATCH_EXCLUDED_TYPES}

    text_tokens = [t.lower() for t in re.findall(r"[A-Za-z0-9_]+", text)]
    lowered = text.lower()
    hints = detect_type_hints(text)

    # (match, token set that produced it)
    candidates: list[tuple[InferenceMatch, set[str]]] = []

    for uuid, meta in inventory.items():
        name = meta.get("name")
        obj_type = meta.get("type")
        if not name or not obj_type:
            continue

        type_words = obj_type.replace("_", " ").lower()

        # An unmistakable name written out in full needs no further proof.
        if _is_distinctive_name(name) and name.lower() in lowered:
            all_tokens = {w.lower() for w in IDENT_SPLIT_RE.findall(name)} - _NOISE_TOKENS
            candidates.append(
                (
                    InferenceMatch(
                        uuid=uuid,
                        name=name,
                        type=obj_type,
                        confidence="exact",
                        evidence=f'the ticket names "{name}" directly',
                    ),
                    all_tokens,
                )
            )
            continue

        # Otherwise every word of some variant of the name must appear.
        best: tuple[set[str], list[str]] | None = None
        for variant in name_variants(name):
            wanted = [w.lower() for w in variant if w.lower() not in _NOISE_TOKENS]
            if not wanted:
                continue
            if all(any(tokens_match(w, t) for t in text_tokens) for w in wanted):
                if best is None or len(wanted) > len(best[0]):
                    best = (set(wanted), variant)
        if best is None:
            continue

        matched_tokens, variant = best
        phrase = " ".join(variant).lower()

        if hints and obj_type in hints:
            confidence: Literal["exact", "high", "medium", "low"] = "high"
            evidence = f'matched "{phrase}", and the ticket says {type_words}'
        elif len(matched_tokens) > 1:
            # A multi-word name is specific enough to stand without a type hint.
            confidence = "high"
            evidence = f'matched all of "{phrase}" in the ticket text'
        elif hints and obj_type not in hints:
            confidence = "low"
            named = ", ".join(sorted(h.replace("_", " ").lower() for h in hints))
            evidence = (
                f'matched "{phrase}", but the ticket mentions {named} rather than {type_words}'
            )
        else:
            confidence = "medium"
            evidence = f'matched "{phrase}" in the ticket text'

        candidates.append(
            (
                InferenceMatch(
                    uuid=uuid, name=name, type=obj_type, confidence=confidence, evidence=evidence
                ),
                matched_tokens,
            )
        )

    if not candidates:
        return [], []

    # Subsumption. "task creation process model" matches both Task and
    # PT Create Task; the more specific name is what the ticket meant. A
    # candidate whose words are a strict subset of another's is dropped.
    #
    # Except across types the ticket named. "I changed the project recordtype"
    # matches the Project record type on one token, and PT Create Project on
    # two ("create" also matches "creation" in a summary about other work), so
    # the subset rule used to discard the very object the ticket described. A
    # candidate whose type the ticket explicitly mentions is never superseded by
    # a candidate of a different type.
    accepted: list[InferenceMatch] = []
    rejected: list[InferenceMatch] = []
    for match, tokens in candidates:
        type_named = bool(hints) and match.type in hints
        subsumed_by = next(
            (
                other.name
                for other, other_tokens in candidates
                if other.uuid != match.uuid and tokens and tokens < other_tokens
                and not (type_named and other.type != match.type)
            ),
            None,
        )
        if subsumed_by:
            rejected.append(
                match.model_copy(
                    update={
                        "evidence": f"{match.evidence}; superseded by the more specific {subsumed_by}"
                    }
                )
            )
            continue
        accepted.append(match)

    order = {"exact": 0, "high": 1, "medium": 2, "low": 3}
    accepted.sort(key=lambda m: (order[m.confidence], m.name))
    return accepted, rejected


# --------------------------------------------------------------------------- #
# Workflow errors -> HTTP codes
# --------------------------------------------------------------------------- #
class WorkflowError(Exception):
    """A packaging workflow failure that maps onto a specific HTTP status."""

    http_status = status.HTTP_500_INTERNAL_SERVER_ERROR
    code = "workflow_error"

    def __init__(self, message: str, *, details: Any = None):
        super().__init__(message)
        self.message = message
        self.details = details


class ObjectsNotFoundError(WorkflowError):
    http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "objects_not_found"


class ObjectsNotInferredError(WorkflowError):
    """The ticket named no objects and the text did not identify any.

    Refusing is deliberate: guessing here produces a package that looks
    successful and contains the wrong thing.
    """

    http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "objects_not_inferred"


class AmbiguousObjectError(WorkflowError):
    http_status = status.HTTP_409_CONFLICT
    code = "ambiguous_object"


class ObjectValidationError(WorkflowError):
    http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "object_validation_failed"


class PackagingError(WorkflowError):
    http_status = status.HTTP_502_BAD_GATEWAY
    code = "packaging_failed"


class PackageTooLargeError(WorkflowError):
    """v2 needs more objects than `max_objects` allows. A required object is never dropped silently."""

    http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "package_too_large"


class ReviewRejectedError(WorkflowError):
    """A review decision that cannot be applied (unknown object, missing conflict decision...)."""

    http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "review_rejected"


class TicketClaimConflictError(WorkflowError):
    """Another ticket claimed a version this run was about to claim (a race lost). Nothing was claimed."""

    http_status = status.HTTP_409_CONFLICT
    code = "claim_conflict"


class EvidenceUnavailableError(WorkflowError):
    """v2 cannot decide without its evidence, so (unlike shadow mode) a failure here fails the run."""

    http_status = status.HTTP_502_BAD_GATEWAY
    code = "evidence_unavailable"


_app_locks: dict[str, asyncio.Lock] = {}


def app_lock(app_uuid: str) -> asyncio.Lock:
    """One lock per application: discovery, tiers and claim writes of a v2 run are one critical section,
    so two webhooks at the same moment cannot both claim the same versions."""
    key = f"{id(asyncio.get_running_loop())}:{app_uuid}"           # a lock belongs to one event loop
    lock = _app_locks.get(key)
    if lock is None:
        lock = _app_locks[key] = asyncio.Lock()
    return lock


class ConfigurationError(WorkflowError):
    http_status = status.HTTP_500_INTERNAL_SERVER_ERROR
    code = "configuration_error"


class ApplicationNotFoundError(WorkflowError):
    http_status = status.HTTP_422_UNPROCESSABLE_ENTITY
    code = "application_not_found"


class DeploymentError(WorkflowError):
    """An export or deploy step failed, timed out, or returned an error status."""

    http_status = status.HTTP_502_BAD_GATEWAY
    code = "deployment_failed"


class PollResponseError(DeploymentError):
    """A status poll answered with something that is not a recognised status object.

    Plain text, a missing or unknown status, an explicit error object, or a poll
    that returned without completing: none of these is evidence that an export,
    inspection or deploy succeeded, and none proves it failed (the deploy may
    well have run). So the run ends `needs_attention` and a person looks, rather
    than being reported as a success or as a clean failure.
    """

    code = "deployment_poll_unreadable"


class InventoryIncompleteError(WorkflowError):
    """The application inventory could not be loaded completely.

    Picking from a partial inventory would silently miss objects, so packaging
    refuses instead.
    """

    http_status = status.HTTP_502_BAD_GATEWAY
    code = "inventory_incomplete"


class DryRunViolation(WorkflowError):
    """A dry run tried to call an MCP tool that changes Appian.

    This is a programming error, never a user error. The guard sits in
    PackagingWorkflow._call, which every packaging MCP call goes through, so a
    dry run cannot create a package even if a future step forgets the flag. A
    new step must not call `self.hub` directly.
    """

    http_status = status.HTTP_500_INTERNAL_SERVER_ERROR
    code = "dry_run_violation"


# Set for the duration of one packaging run. A ContextVar rather than workflow
# state because one PackagingWorkflow serves concurrent runs; each asyncio task
# gets its own copy of the context.
_DRY_RUN: contextvars.ContextVar[bool] = contextvars.ContextVar("picker_dry_run", default=False)


def is_read_only_tool(tool: str) -> bool:
    """True for Dev MCP tools a dry run may call."""
    return tool.startswith(DRY_RUN_ALLOWED_PREFIXES)


def http_status_for(exc: BaseException) -> int:
    """Translate any workflow or MCP failure into a response status code."""
    if isinstance(exc, WorkflowError):
        return exc.http_status
    if isinstance(exc, McpUnavailableError):
        return status.HTTP_503_SERVICE_UNAVAILABLE
    if isinstance(exc, McpTimeoutError):
        return status.HTTP_504_GATEWAY_TIMEOUT
    if isinstance(exc, (McpToolError, McpError)):
        return status.HTTP_502_BAD_GATEWAY
    return status.HTTP_500_INTERNAL_SERVER_ERROR


def ticket_text(payload: "JiraWebhookPayload") -> str:
    """The prose the orchestrator reads: summary plus every comment."""
    parts = [payload.summary or ""] + list(payload.metadata.comments)
    return "\n".join(p for p in parts if p.strip())


def error_code_for(exc: BaseException) -> str:
    if isinstance(exc, WorkflowError):
        return exc.code
    if isinstance(exc, McpUnavailableError):
        return "mcp_unavailable"
    if isinstance(exc, McpTimeoutError):
        return "mcp_timeout"
    if isinstance(exc, McpToolError):
        return "mcp_tool_error"
    if isinstance(exc, McpError):
        return "mcp_error"
    return "internal_error"


# --------------------------------------------------------------------------- #
# Pydantic models - incoming Jira payload
# --------------------------------------------------------------------------- #
class ObjectRef(BaseModel):
    """One seed object named by the ticket.

    A ticket may list a plain string (UUID or display name) or this object,
    which pins the Appian type and skips type discovery.
    """

    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, min_length=1, max_length=255)
    uuid: str | None = Field(default=None, min_length=1, max_length=255)
    type: str | None = Field(default=None, description="e.g. RECORD_TYPE, INTERFACE, PROCESS_MODEL")

    @model_validator(mode="after")
    def _need_one_identifier(self) -> "ObjectRef":
        if not (self.name or self.uuid):
            raise ValueError("each object needs at least a 'name' or a 'uuid'")
        if self.type is not None and normalize_object_type(self.type) is None:
            raise ValueError(
                f"unrecognized object type {self.type!r}; expected one of {sorted(PACKAGE_OBJECT_TYPES)}"
            )
        return self

    @property
    def label(self) -> str:
        return self.uuid or self.name or "<unnamed>"


class JiraMetadata(BaseModel):
    """The `metadata` block of the simulated Jira webhook.

    `appian_objects_to_package` is a *seed* list: the one or two objects the
    developer actually touched. The orchestrator expands it.
    """

    model_config = ConfigDict(extra="forbid")

    comments: list[str] = Field(default_factory=list)
    # Optional on purpose. Most tickets name no objects; the orchestrator then
    # infers them from the summary and comments against the app inventory.
    appian_objects_to_package: list[ObjectRef] = Field(default_factory=list)
    target_env: str = Field(..., min_length=1, max_length=120)

    # Which application the ticket is about.
    application_name: str | None = None
    application_uuid: str | None = None

    # Expansion controls.
    expand_dependencies: bool = True
    expansion_depth: int = Field(default=DEFAULT_EXPANSION_DEPTH, ge=0, le=5)
    max_objects: int = Field(default=DEFAULT_MAX_OBJECTS, ge=1, le=200)

    # Who worked on the ticket, for change attribution (all optional). The id
    # format is set by JIRA_USER_ID_FORMAT and translated by JIRA_TO_APPIAN_USERS.
    developers: list[str] = Field(default_factory=list)
    assignee: str | None = Field(default=None, max_length=255)
    # When work began, if the sender knows it. Otherwise the In Progress event is used.
    work_started_at: datetime | None = None

    @field_validator("comments", mode="before")
    @classmethod
    def _coerce_comments(cls, value: Any) -> Any:
        """Accept a single string as well as a list, which Jira exports do."""
        if value is None:
            return []
        if isinstance(value, str):
            return [value]
        return value

    @field_validator("appian_objects_to_package", mode="before")
    @classmethod
    def _coerce_objects(cls, value: Any) -> Any:
        """Allow bare strings ("Project", or a UUID) alongside full objects."""
        if not isinstance(value, list):
            return value
        coerced: list[Any] = []
        for item in value:
            if isinstance(item, str):
                text = item.strip()
                if not text:
                    raise ValueError("object entries cannot be blank")
                coerced.append({"uuid": text} if _looks_like_identifier(text) else {"name": text})
            else:
                coerced.append(item)
        return coerced


class JiraWebhookPayload(BaseModel):
    """Strictly validated Jira webhook body.

    `extra="forbid"` is deliberate: an unexpected field means the sender and the
    orchestrator disagree about the contract, and silently dropping it would
    hide that.
    """

    model_config = ConfigDict(extra="forbid")

    ticket_id: str = Field(..., pattern=r"^[A-Z][A-Z0-9_]*-\d+$", examples=["APP-1234"])
    status: str = Field(..., min_length=1, max_length=120)
    metadata: JiraMetadata

    summary: str | None = Field(default=None, max_length=500)
    event_id: str | None = None
    timestamp: datetime | None = None

    @property
    def is_trigger(self) -> bool:
        """True when this transition should start the packaging workflow.

        Compared case-insensitively with surrounding whitespace removed, since
        Jira workflow names vary in capitalization between projects.
        """
        return self.status.strip().casefold() == TRIGGER_STATUS.casefold()

    @property
    def is_in_progress(self) -> bool:
        """True when the ticket moved to In Progress: start of its work window."""
        return self.status.strip().casefold() == IN_PROGRESS_STATUS.casefold()


# --------------------------------------------------------------------------- #
# Pydantic models - outgoing
# --------------------------------------------------------------------------- #
class StepReport(BaseModel):
    name: str
    status: Literal["pending", "running", "ok", "failed", "skipped", "warning"] = "pending"
    detail: str | None = None
    data: Any = None
    # Problems the step worked around (a failed lookup, for example), so `data`
    # keeps one shape. Optional and absent when there were none.
    issues: list[dict[str, Any]] | None = None
    started_at: str | None = None
    finished_at: str | None = None


class SelectedObject(BaseModel):
    """An object the orchestrator decided belongs in the package."""

    uuid: str
    name: str | None = None
    type: str | None = None
    origin: Literal["seed", "inferred", "dependent"] = "seed"
    reason: str | None = None
    depth: int = 0
    confidence: str | None = None
    validation: dict[str, Any] | None = None
    # PICKER_MODE=v2 only (optional): the tier the object earned, the signals behind it and its
    # change summary. Left out of the JSON entirely when unset, so legacy output is unchanged.
    tier: str | None = None
    signals: list[dict[str, Any]] | None = None
    change_summary: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_v2_fields(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for key in ("tier", "signals", "change_summary"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class UnresolvedSeed(BaseModel):
    requested: str
    error: str


class RunReport(BaseModel):
    run_id: str
    ticket_id: str
    jira_status: str
    target_env: str
    # `needs_review` (PICKER_MODE=v2): the proposal needs a person; POST /runs/{id}/review continues it.
    # `held`: a reviewer held it; nothing was claimed or packaged.
    state: Literal["queued", "running", "succeeded", "failed", "needs_review", "held"] = "queued"
    application_uuid: str | None = None
    application_name: str | None = None
    package_uuid: str | None = None
    package_name: str | None = None
    seeds: list[str] = Field(default_factory=list)
    selected: list[SelectedObject] = Field(default_factory=list)
    unresolved: list[UnresolvedSeed] = Field(default_factory=list)
    steps: list[StepReport] = Field(default_factory=list)
    error: str | None = None
    error_code: str | None = None
    http_status: int | None = None
    started_at: str = Field(default_factory=_now)
    finished_at: str | None = None
    # True when the run was a dry run: objects were picked and validated, but no
    # package was created and nothing in Appian was changed.
    dry_run: bool = False
    # Shadow-mode change evidence (PICKER_V2_EVIDENCE): a compact summary. The
    # full detail is in the `evidence_shadow` step. It never affects `selected`.
    evidence: dict[str, Any] | None = None
    # PICKER_MODE=v2 only: the proposal (auto, review, excluded, conflicts), each entry with its
    # reason, signals and evidence. Left out of the JSON when unset, so legacy output is unchanged.
    proposal: dict[str, Any] | None = None
    # PICKER_MODE=v2 real runs only: the reviewer's decisions, and the claims this run wrote.
    review: dict[str, Any] | None = None
    claims: dict[str, Any] | None = None
    # What a needs_review run needs to continue (the ticket payload, inventory and evidence). In memory
    # only, like the run store, and never serialised.
    _resume: dict[str, Any] | None = PrivateAttr(default=None)
    # Object descriptions from the inventory listing, used only by the shadow-mode
    # intent matcher. Private so it never appears in the report JSON.
    _descriptions: dict[str, str] = PrivateAttr(default_factory=dict)

    # --- Deployment (populated by the on-demand deploy workflow) --- #
    # Separate from the packaging `state`/`steps` above: a run can succeed at
    # packaging and later be deployed (or re-deployed) independently.
    # "needs_attention" means inspection surfaced errors the auto-fix loop could
    # not resolve - the package exists but was deliberately not deployed.
    deploy_state: Literal["none", "running", "succeeded", "failed", "needs_attention"] = "none"
    deploy_target_env: str | None = None
    deploy_requested_by: str | None = None
    export_uuid: str | None = None
    inspection_uuid: str | None = None
    deploy_uuid: str | None = None
    deploy_log: str | None = None
    deploy_error: str | None = None
    deploy_error_code: str | None = None
    deploy_steps: list[StepReport] = Field(default_factory=list)
    deploy_started_at: str | None = None
    deploy_finished_at: str | None = None

    @model_serializer(mode="wrap")
    def _omit_unset_proposal(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        for key in ("proposal", "review", "claims"):
            if data.get(key) is None:
                data.pop(key, None)
        return data


class ReviewRequest(BaseModel):
    """Body for POST /runs/{run_id}/review: a person's decisions on a `needs_review` run."""

    model_config = ConfigDict(extra="forbid")

    reviewer: str = Field(..., min_length=1, max_length=200)
    include: list[str] = Field(default_factory=list, description="Objects (inventory uuids) to add to the package")
    exclude: list[str] = Field(default_factory=list, description="Candidates of the proposal to drop")
    conflict_decisions: dict[str, Literal["bundle", "hold", "override"]] = Field(
        default_factory=dict, description="One per conflicting object: bundle, hold or override")


class ReviewPlan:
    """The outcome of checking a review: the final set and what was decided."""

    def __init__(self, *, reviewer: str, decisions: dict[str, str]):
        self.reviewer = reviewer
        self.decisions = decisions
        self.selected: dict[str, SelectedObject] = {}
        self.included: list[str] = []
        self.excluded: list[dict[str, Any]] = []
        self.hold: list[str] = []
        self.overrides: list[str] = []


class DeployRequest(BaseModel):
    """Body for POST /runs/{run_id}/deploy - promote a finished run's package.

    `extra="forbid"` keeps the deploy contract explicit, matching the inbound
    webhook models. Inspection is on by default (3-a); `inspect_first=False`
    would deploy without the inspect gate, which also disables the auto-fix loop.
    """

    model_config = ConfigDict(extra="forbid")

    target_env: str = Field(..., min_length=1, max_length=120)
    inspect_first: bool = True
    # Objects that were saved after packaging and may ship anyway (the drift check, Phase 5b).
    accept_drift: list[str] = Field(default_factory=list)
    # Who asked (the Release Console sends the logged-in Appian user). Recorded on the run.
    requested_by: str | None = Field(default=None, max_length=200)


class WebhookAccepted(BaseModel):
    action: Literal["accepted"] = "accepted"
    run_id: str
    ticket_id: str
    status_url: str
    message: str


class WebhookIgnored(BaseModel):
    action: Literal["ignored"] = "ignored"
    ticket_id: str
    received_status: str
    trigger_status: str
    message: str


# --------------------------------------------------------------------------- #
# Run store
# --------------------------------------------------------------------------- #
class RunStore:
    """In-memory run history. A real deployment would persist this."""

    def __init__(self, limit: int = 200):
        self._runs: dict[str, RunReport] = {}
        self._order: list[str] = []
        self._limit = limit
        self._lock = asyncio.Lock()

    async def create(self, report: RunReport) -> None:
        async with self._lock:
            self._runs[report.run_id] = report
            self._order.append(report.run_id)
            while len(self._order) > self._limit:
                self._runs.pop(self._order.pop(0), None)

    def restore(self, report: RunReport) -> None:
        """Put a saved run back (start-up only; no await, nothing else is running)."""
        if report.run_id not in self._runs:
            self._order.append(report.run_id)
        self._runs[report.run_id] = report

    def get(self, run_id: str) -> RunReport | None:
        return self._runs.get(run_id)

    def list(self, limit: int = 20) -> list[RunReport]:
        return [self._runs[r] for r in reversed(self._order[-limit:]) if r in self._runs]


# --------------------------------------------------------------------------- #
# The workflow
# --------------------------------------------------------------------------- #
class EvidenceBundle:
    """What the evidence stage learned, handed to `_step_decide_tiers` (PICKER_MODE=v2)."""

    def __init__(self, **kw: Any):
        self.__dict__.update(kw)


def _blocking_conflicts(proposal: dict[str, Any]) -> list[dict[str, Any]]:
    """Conflicts on objects that could actually ship. An object the proposal excludes (denylist) is not going in."""
    excluded = {e.get("uuid") for e in proposal.get("excluded", [])}
    return [c for c in proposal.get("conflicts", []) if c["object"]["uuid"] not in excluded]


class PackagingWorkflow:
    """Reads a ticket, decides what belongs in the package, and builds it."""

    def __init__(self, hub: McpHub):
        self.hub = hub

    async def _call(self, server: str, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Every MCP call packaging makes goes through here, so the dry-run guard sees it."""
        if _DRY_RUN.get() and not is_read_only_tool(tool):
            raise DryRunViolation(f"dry run refused to call {server}.{tool}, which changes Appian")
        return await self.hub.call(server, tool, args or {})

    async def _dev(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        return await self._call(DEV_MCP, tool, args)

    def _step(self, report: RunReport, name: str) -> StepReport:
        step = StepReport(name=name, status="running", started_at=_now())
        report.steps.append(step)
        return step

    async def run(
        self, payload: JiraWebhookPayload, report: RunReport, *, dry_run: bool = False
    ) -> RunReport:
        """Pick, validate and package. With `dry_run`, stop before creating anything.

        A dry run picks and validates exactly like a real run, then records what
        it would have packaged. Every Dev MCP call it makes is read-only.
        """
        report.state = "running"
        report.dry_run = dry_run
        token = _DRY_RUN.set(dry_run)
        mode = picker_mode()
        try:
            seeds = self._step_read_ticket(payload, report)
            inventory = await self._step_resolve_application(payload, report)
            if seeds:
                selected = await self._step_resolve_seeds(seeds, inventory, report)
            elif mode == "v2":
                # v2 does not need the ticket to name objects: the change evidence finds them.
                try:
                    selected = self._step_infer_objects(payload, inventory, report)
                except ObjectsNotInferredError as exc:
                    selected = {}
                    report.steps[-1].status = "warning"
                    report.steps[-1].detail = f"{exc.message} v2 continues on the change evidence."
            else:
                selected = self._step_infer_objects(payload, inventory, report)
            selected = await self._step_expand(payload, selected, inventory, report)
            if mode == "v2" and dry_run:
                bundle = await self._step_evidence_shadow(
                    payload, selected, inventory, report, dry_run=dry_run, strict=True)
                self._step_decide_tiers(payload, selected, inventory, report, bundle)
            elif mode == "v2":
                # Discovery, tiers and the claim write are one critical section per application.
                async with app_lock(report.application_uuid or ""):
                    bundle = await self._step_evidence_shadow(
                        payload, selected, inventory, report, dry_run=dry_run, strict=True)
                    self._step_decide_tiers(payload, selected, inventory, report, bundle)
                    if self._review_gate(report, payload, inventory, bundle):
                        return report                                   # needs_review: a person decides
                    await self._v2_ship(payload, report, bundle, inventory)
            else:
                if mode == "shadow":
                    await self._step_evidence_shadow(payload, selected, inventory, report, dry_run=dry_run)
                await self._step_validate(payload, selected, report)
                if dry_run:
                    self._step_package_dry_run(payload, selected, report)
                else:
                    await self._step_package(payload, selected, report)
                await self._step_check_target_env(payload, report)
        except BaseException as exc:  # noqa: BLE001 - recorded on the run report
            report.state = "failed"
            report.error = str(exc)
            report.error_code = error_code_for(exc)
            report.http_status = http_status_for(exc)
            report.finished_at = _now()
            if report.steps and report.steps[-1].status == "running":
                report.steps[-1].status = "failed"
                report.steps[-1].detail = str(exc)
                report.steps[-1].finished_at = _now()
            log.error("[%s] %s failed: %s", report.run_id, payload.ticket_id, exc)
            persist_run(report)
            raise
        finally:
            _DRY_RUN.reset(token)
        report.state = "succeeded"
        report.http_status = status.HTTP_200_OK
        report.finished_at = _now()
        persist_run(report)
        if dry_run:
            log.info("[%s] %s dry run picked %d object(s); no package created",
                     report.run_id, payload.ticket_id, len(report.selected))
        else:
            log.info("[%s] %s packaged as %s", report.run_id, payload.ticket_id, report.package_uuid)
        return report

    # -- Step 1: read the ticket -------------------------------------------- #
    def _step_read_ticket(self, payload: JiraWebhookPayload, report: RunReport) -> list[ObjectRef]:
        step = self._step(report, "read_ticket")
        seeds = payload.metadata.appian_objects_to_package
        report.seeds = [s.label for s in seeds]
        app_label = (
            payload.metadata.application_name or payload.metadata.application_uuid or "default"
        )
        step.status = "ok"
        step.detail = (
            f"{len(seeds)} seed object(s) named in ticket; application={app_label}"
            if seeds
            else f"no objects named; will infer from the ticket text; application={app_label}"
        )
        step.data = {
            "seeds": [s.model_dump(exclude_none=True) for s in seeds],
            "application_name": payload.metadata.application_name,
            "application_uuid": payload.metadata.application_uuid,
            "expand_dependencies": payload.metadata.expand_dependencies,
            "expansion_depth": payload.metadata.expansion_depth,
            "comments": payload.metadata.comments,
        }
        step.finished_at = _now()
        log.info("[%s] Step 1: %s", report.run_id, step.detail)
        return seeds

    # -- Step 2: resolve the application + inventory ------------------------ #
    async def resolve_application_ref(self, payload: JiraWebhookPayload) -> tuple[str, str | None]:
        """Resolve the ticket's application to `(uuid, name)`.

        Shared by packaging and the In Progress event, so both agree on which
        application a ticket is about.
        """
        meta = payload.metadata
        app_uuid: str | None = meta.application_uuid
        app_name: str | None = meta.application_name

        if app_uuid is None and app_name:
            # A plain-text answer is an error, not "no such application".
            listing = require_dict(
                await self._dev("listApplications", {"query": app_name, "limit": 50}),
                tool="listApplications", server=DEV_MCP,
            )
            rows = self._rows(listing, "applications")
            target = app_name.strip().casefold()
            exact = [r for r in rows if str(r.get("name", "")).strip().casefold() == target]
            if len(exact) > 1:
                raise AmbiguousObjectError(f"application name {app_name!r} matched {len(exact)} applications")
            if not exact:
                near = sorted({str(r.get("name")) for r in rows if r.get("name")})[:5]
                raise ApplicationNotFoundError(
                    f"no application named {app_name!r}" + (f"; similar: {', '.join(near)}" if near else "")
                )
            app_uuid = str(exact[0]["uuid"])
            app_name = str(exact[0].get("name", app_name))

        if app_uuid is None:
            app_uuid = DEFAULT_APP_UUID
            if not app_uuid:
                raise ConfigurationError(
                    "no target application: set metadata.application_name, metadata.application_uuid, "
                    "or the APPIAN_DEFAULT_APP_UUID environment variable"
                )
        return app_uuid, app_name

    async def _step_resolve_application(
        self, payload: JiraWebhookPayload, report: RunReport
    ) -> dict[str, dict[str, Any]]:
        """Resolve the app and load its objects.

        The inventory is the fence around expansion: only objects belonging to
        this application are eligible for the package.
        """
        step = self._step(report, "resolve_application")
        app_uuid, app_name = await self.resolve_application_ref(payload)
        descriptions: dict[str, str] = {}
        inventory = await self._load_inventory(app_uuid, descriptions)
        report._descriptions = descriptions
        report.application_uuid = app_uuid
        report.application_name = app_name
        step.status = "ok"
        step.detail = f"application {app_name or app_uuid} has {len(inventory)} packageable object(s)"
        step.data = {
            "application_uuid": app_uuid,
            "application_name": app_name,
            "inventory": [
                {"uuid": k, "name": v.get("name"), "type": v.get("type")} for k, v in inventory.items()
            ],
        }
        step.finished_at = _now()
        log.info("[%s] Step 2: %s", report.run_id, step.detail)
        return inventory

    async def _load_inventory(
        self, app_uuid: str, descriptions: dict[str, str] | None = None
    ) -> dict[str, dict[str, Any]]:
        """Build identifier -> {name, type} for every packageable object in the app.

        Truncated types are paged in full, and CDTs are keyed by `typeReference`.
        An inventory that cannot be loaded completely fails the run: picking
        from part of the application would silently miss objects.
        """
        inventory, issues = await load_app_inventory(self._dev, app_uuid, descriptions)
        if issues:
            summary = "; ".join(f"{i['bucket']}: {i['problem']}" for i in issues)
            raise InventoryIncompleteError(
                f"the inventory of application {app_uuid} could not be loaded completely "
                f"({summary}); refusing to pick objects from a partial inventory",
                details=issues,
            )
        return inventory

    # -- Shadow mode: change evidence, recorded and never acted on ---------- #
    async def _step_evidence_shadow(
        self,
        payload: JiraWebhookPayload,
        selected: dict[str, SelectedObject],
        inventory: dict[str, dict[str, Any]],
        report: RunReport,
        *,
        dry_run: bool,
        strict: bool = False,
    ) -> "EvidenceBundle | None":
        """Work out what is pending and who made each change, next to today's picking.

        With `strict` (PICKER_MODE=v2, which decides the picks from this evidence) a failure is
        not softened: an object cap overflow fails the run as `package_too_large`, and any
        other failure as `evidence_unavailable`. Returns the evidence for `_step_decide_tiers`.

        Shadow mode: the result is recorded in this step and in `report.evidence`
        and is never used to change `selected`. A failure here is a warning, not
        a failed run. Only read-only Dev MCP tools are called, a dry run opens
        the ledger read-only, and a real run writes only its own ready marker
        and the configured baseline.
        """
        step = self._step(report, "evidence_shadow")
        meta = payload.metadata
        env, env_note = await resolve_ledger_env(self._call, meta.target_env)
        if env_note:
            log.info("[%s] %s", report.run_id, env_note)
        try:
            app_uuid = report.application_uuid or ""
            ended_at = parse_ts(payload.timestamp) or _utcnow()
            ledger = get_ledger(readonly=dry_run)
            ctx = EvidenceContext(self._dev)
            pending = await discover_pending(
                ctx, ledger, EVIDENCE_CONFIG, app_uuid=app_uuid, app_name=report.application_name,
                env=env, inventory=inventory,
            )
            developers = meta.developers or ([meta.assignee] if meta.assignee else [])
            claims = ledger.claims_for(app_uuid)               # empty until Phase 5b writes claims
            others = ledger.other_in_progress(app_uuid, payload.ticket_id)
            attribution = await attribute_changes(
                ctx, ledger, EVIDENCE_CONFIG, pending, ticket_id=payload.ticket_id, app_uuid=app_uuid,
                jira_developers=developers, work_started_at=parse_ts(meta.work_started_at), ended_at=ended_at,
                claims=claims, independent=TIER_CONFIG.independent,
            )
            comparison = compare_with_picks(
                pending, attribution, {u: {"name": s.name} for u, s in selected.items()}
            )

            # Change summaries and intent matching. Read-only and sequential. A
            # failure here is recorded and leaves the rest of the evidence intact.
            summaries_data: dict[str, Any] | None = None
            intent_data: dict[str, Any] | None = None
            summaries_error: str | None = None
            graph_data: dict[str, Any] | None = None
            graph_error: dict[str, Any] | None = None
            run_summaries = intent = plan = None
            tmp_root = Path(tempfile.mkdtemp(prefix="picker-", dir=PICKER_TMP_DIR))
            try:
                run_summaries = await summarize_changes(
                    ctx, pending, attribution, inventory,
                    tmpdir=tmp_root, max_objects=PICKER_SUMMARY_MAX_OBJECTS,
                )
                summaries_data = run_summaries.to_dict()
                intent = match_intent(
                    ticket_text(payload), pending.objects, inventory,
                    summaries=run_summaries.by_uuid(), foreign_summaries=run_summaries.foreign_by_uuid(),
                    descriptions=report._descriptions,
                    config=IntentConfig.from_env(),
                )
                intent_data = intent.to_dict()
                # Phase 4: what v2 would add (required precedents, conditional dependents). Recorded only.
                try:
                    plan = await build_v2_plan(
                        ctx, run_summaries.fetcher, pending=pending, inventory=inventory,
                        seeds={u: (s.reason or s.origin) for u, s in selected.items() if s.origin != "dependent"},
                        eligible={c.uuid: c.eligible_reason for c in intent.candidates if c.eligible},
                        classes={o.uuid: [v.klass for v in o.versions] for o in attribution.objects},
                        summaries=run_summaries.by_uuid(),
                        today={u: s.model_dump(exclude_none=True, exclude={"validation"}) for u, s in selected.items()},
                        rules=GraphRules(
                            package_types=frozenset(PACKAGE_OBJECT_TYPES), blocklist=frozenset(EXPANSION_TYPE_BLOCKLIST),
                            normalize_type=normalize_object_type, raw_token=raw_type_token,
                            max_objects=payload.metadata.max_objects, application_uuid=report.application_uuid),
                    )
                    graph_data = plan.to_dict()
                except PrecedentCapExceeded as exc:
                    log.warning("[%s] v2 plan: %s", report.run_id, exc)
                    graph_error = exc.to_dict()
                except DryRunViolation:
                    raise
                except Exception as exc:  # noqa: BLE001 - shadow mode must never fail a run
                    log.warning("[%s] v2 plan failed: %s", report.run_id, exc)
                    graph_error = {"code": "v2_plan_failed", "message": f"{type(exc).__name__}: {str(exc)[:300]}"}
            except DryRunViolation:
                raise
            except Exception as exc:  # noqa: BLE001 - shadow mode must never fail a run
                log.warning("[%s] change summaries failed: %s", report.run_id, exc)
                summaries_error = f"{type(exc).__name__}: {str(exc)[:300]}"
            finally:
                shutil.rmtree(tmp_root, ignore_errors=True)

            if strict:                                          # v2 cannot decide without its evidence
                if graph_error and graph_error["code"] == PrecedentCapExceeded.code:
                    raise PackageTooLargeError(graph_error["message"], details=graph_error)
                if summaries_error or graph_error:
                    raise EvidenceUnavailableError(
                        "v2 cannot pick without its change evidence: "
                        + (summaries_error or graph_error["message"]), details=summaries_error or graph_error)

            writes: list[str] = []
            if not dry_run:
                configured = EVIDENCE_CONFIG.baseline_for(app_uuid, report.application_name)
                if configured is not None and ledger.seed_baseline_if_absent(app_uuid, env, configured):
                    writes.append("app_baseline")
                mapped = attribution.developers
                ledger.mark_ready(
                    payload.ticket_id, app_uuid, ready_at=ended_at,
                    assignee=meta.assignee or (developers[0] if developers else None),
                    appian_user=next((d.appian for d in mapped if d.appian), None),
                    developers=[{"jira": d.jira, "appian": d.appian} for d in mapped],
                )
                writes.append("inflight")

            warnings = (
                pending.warnings + attribution.warnings + pending.draft_warnings
                + [{"code": "no_version_history", **f} for f in pending.history_fallbacks]
            )
            step.status = "warning" if warnings or graph_error else "ok"
            step.detail = (
                f"{'v2 evidence' if strict else 'shadow mode (picks unchanged)'}: "
                f"{len(pending.objects)} pending object(s), "
                f"attribution mode {attribution.mode}; "
                f"{len(comparison['picked_not_pending'])} picked but not pending, "
                f"{len(comparison['pending_not_picked'])} pending but not picked"
            )
            if graph_data:
                step.detail += (
                    f"; v2 would add {len(graph_data['required_precedents'])} required precedent(s) and "
                    f"{len(graph_data['conditional_dependents']['included'])} dependent(s), "
                    f"{len(graph_data['review_items'])} review item(s)")
            if graph_error:
                # Shadow mode cannot fail the run, so this is as loud as it can be: a warning with the code.
                step.detail += f"; V2 PLAN ERROR {graph_error['code']}: {graph_error['message']}"
            step.data = {
                "shadow": True,
                "dry_run": dry_run,
                "pending": pending.to_dict(),
                "attribution": attribution.to_dict(),
                "comparison": comparison,
                "change_summaries": summaries_data,
                "intent": intent_data,
                "v2_plan": graph_data,
                **({"v2_plan_error": graph_error} if graph_error else {}),
                **({"change_summaries_error": summaries_error} if summaries_error else {}),
                "calls": dict(ctx.calls),
                "ledger_writes": writes,
            }
            report.evidence = {
                "shadow": True,
                "mode": attribution.mode,
                "mode_reason": attribution.mode_reason,
                "baseline": pending.baseline.isoformat() if pending.baseline else None,
                "changed_set_source": attribution.changed_set_source,
                "pending": [o.name or o.uuid for o in pending.objects],
                "picked_not_pending": [o["name"] or o["uuid"] for o in comparison["picked_not_pending"]],
                "pending_not_picked": [o["name"] or o["uuid"] for o in comparison["pending_not_picked"]],
                "warnings": [w.get("code") for w in warnings],
                "summaries": [
                    {"name": s["name"] or s["uuid"], "type": s["type"], "scope": s["scope"], "is_new": s["is_new"],
                     "is_breaking": s["is_breaking"], "text": s["summary_text"]}
                    for s in (summaries_data or {}).get("summaries", [])
                ],
                "intent": [
                    {"name": c["name"] or c["uuid"], "pending": c["pending"], "text_score": c["text_score"],
                     "strong": c["strong"], "eligible": c["eligible"], "matched": c["matched_terms"]}
                    for c in (intent_data or {}).get("candidates", [])
                ],
                **({"summaries_error": summaries_error} if summaries_error else {}),
                "v2": (
                    {
                        "required_precedents": [r["name"] or r["uuid"] for r in graph_data["required_precedents"]],
                        "conditional_included": [r["name"] or r["uuid"]
                                                 for r in graph_data["conditional_dependents"]["included"]],
                        "conditional_excluded": len(graph_data["conditional_dependents"]["excluded"]),
                        "review_items": len(graph_data["review_items"]),
                        "not_packageable": len(graph_data["required_but_not_packageable"]),
                        "conflict_candidates": len(graph_data["conflict_candidates"]),
                        "v2_only": [r["name"] or r["uuid"] for r in graph_data["comparison"]["v2_only"]],
                        "today_only": [r["name"] or r["uuid"] for r in graph_data["comparison"]["today_only"]],
                    } if graph_data else None
                ),
                **({"v2_error": graph_error["code"]} if graph_error else {}),
            }
            bundle = EvidenceBundle(
                pending=pending, attribution=attribution, run_summaries=run_summaries, intent=intent, plan=plan,
                claims=claims, others=others, ledger=ledger, ended_at=ended_at, env=env)
        except (DryRunViolation, WorkflowError):
            raise  # a guard trip is a bug, never "evidence unavailable"; v2 errors carry their own code
        except Exception as exc:  # noqa: BLE001 - shadow mode must never fail a run
            if strict:
                raise EvidenceUnavailableError(f"v2 cannot pick without its change evidence: {exc}") from exc
            log.warning("[%s] evidence shadow failed: %s", report.run_id, exc)
            step.status = "warning"
            step.detail = f"evidence unavailable (shadow mode, picks unaffected): {exc}"
            step.data = {"shadow": True, "error": str(exc)[:500], "error_type": type(exc).__name__}
            bundle = None
        step.finished_at = _now()
        log.info("[%s] Evidence (shadow): %s", report.run_id, step.detail)
        return bundle

    # -- v2 (dry run only in Phase 5a): conflicts and tiers ------------------ #
    def _step_decide_tiers(
        self,
        payload: JiraWebhookPayload,
        selected: dict[str, SelectedObject],
        inventory: dict[str, dict[str, Any]],
        report: RunReport,
        bundle: "EvidenceBundle | None",
    ) -> None:
        """Turn the evidence into a proposal: auto, review, excluded and conflicts, each with its reasons.

        In v2 mode the picks are the `auto` objects; everything else is in `report.proposal`. Nothing is
        written and no Appian call is made here.
        """
        step = self._step(report, "decide_tiers")
        if bundle is None:
            raise EvidenceUnavailableError("v2 cannot decide tiers without its change evidence")
        pending = bundle.pending
        deleted = [
            {"uuid": u, "name": None, "type": None, "shipped_token": row.version_token}
            for u, row in bundle.ledger.shipped_for(report.application_uuid or "", bundle.env).items()
            if u not in inventory
        ]
        proposal = build_proposal(
            pending=pending, attribution=bundle.attribution, inventory=inventory,
            summaries=bundle.run_summaries.by_uuid(), foreign_summaries=bundle.run_summaries.foreign_by_uuid(),
            summary_skipped={s["uuid"]: s["reason"] for s in bundle.run_summaries.skipped},
            intent=bundle.intent, plan=bundle.plan,
            today={u: s.model_dump(exclude_none=True, exclude={"validation"}) for u, s in selected.items()},
            others=bundle.others, claims=bundle.claims, cfg=TIER_CONFIG, deleted=deleted,
            draft_warnings=pending.draft_warnings, ended_at=bundle.ended_at,
            buffer=EVIDENCE_CONFIG.window_buffer,
        )
        data = proposal.to_dict()
        report.proposal = data
        report.selected = [
            SelectedObject(
                uuid=e["uuid"], name=e["name"], type=e["type"], origin=e["origin"], reason=e["reason"],
                depth=0 if e["origin"] != "dependent" else 1, confidence=e["confidence"], tier=e["tier"],
                signals=e["signals"], change_summary=e["change_summary"])
            for e in proposal.auto
        ]
        report.seeds = [e["name"] or e["uuid"] for e in proposal.auto + proposal.review
                        if any(s["source"] == "seed" for s in e["signals"])]
        counts = data["counts"]
        step.status = "warning" if counts["review"] or counts["conflicts"] or proposal.warnings else "ok"
        step.detail = (
            f"v2 proposal ({proposal.mode}{', independent tickets' if proposal.independent else ''}): "
            f"{counts['auto']} auto, {counts['review']} review, {counts['excluded']} excluded, "
            f"{counts['conflicts']} conflict(s)"
            + (f", {counts['flags']} flag(s)" if proposal.independent else "")
            + ("; dry run, nothing packaged" if report.dry_run else "")
        )
        step.data = data
        step.finished_at = _now()
        log.info("[%s] Tiers: %s", report.run_id, step.detail)

    # -- v2 real runs (Phase 5b): review gate, claims, review decisions ------ #
    def _review_gate(
        self, report: RunReport, payload: JiraWebhookPayload, inventory: dict[str, dict[str, Any]],
        bundle: "EvidenceBundle",
    ) -> bool:
        """True when the run stops for a person (`needs_review`); False when it can go straight through.

        Straight through only when the proposal has no review items and no conflicts. Excluded objects
        never block: they are not going in.
        """
        step = self._step(report, "review_gate")
        proposal = report.proposal or {}
        n_review, n_conflicts = len(proposal.get("review", [])), len(_blocking_conflicts(proposal))
        if not n_review and not n_conflicts:
            step.status = "ok"
            step.detail = "nothing needs review; the auto objects go straight through"
            step.finished_at = _now()
            return False
        step.status = "warning"
        step.detail = (
            f"{n_review} review item(s) and {n_conflicts} conflict(s) need a person; nothing was validated, packaged "
            f"or claimed. Use 'Review objects' on the board (or POST /runs/{report.run_id}/review) to continue"
        )
        step.data = {"review": n_review, "conflicts": n_conflicts}
        step.finished_at = _now()
        report._resume = {"payload": payload, "inventory": inventory, "bundle": bundle}
        report.state = "needs_review"
        report.http_status = status.HTTP_200_OK
        report.finished_at = _now()
        persist_run(report)                       # a waiting run must survive a restart
        log.info("[%s] %s", report.run_id, step.detail)
        return True

    def _claim_rows(
        self, report: RunReport, bundle: "EvidenceBundle", selected: dict[str, SelectedObject],
        decisions: dict[str, str],
    ) -> tuple[list[dict[str, Any]], set[str]]:
        """One claim per pending version of each object in the package that is this ticket's.

        `bundle` decision: ALL pending versions, since the package ships the object whole; the other
        tickets and users it carries are recorded on each row. `override` and every other object: only
        this ticket's versions. An object with no unshipped changes claims nothing.
        """
        pend = bundle.pending.by_uuid()
        attributed = bundle.attribution.by_uuid()
        conflicts = (report.proposal or {}).get("conflicts", [])
        rows: list[dict[str, Any]] = []
        shared: set[str] = set()
        for uuid, sel in selected.items():
            po = pend.get(uuid)
            if po is None:
                continue
            av = attributed.get(uuid)
            carries: list[str] = []
            if decisions.get(uuid) == "bundle":
                tokens = [v.token for v in po.pending]
                shared.add(uuid)
                for c in conflicts:
                    if c["object"]["uuid"] == uuid:
                        carries += list(c.get("other_tickets") or []) + list(c.get("claimed_by") or [])
                        carries += [f"user:{v['saved_by']}" for v in c.get("versions", [])
                                    if v.get("class") != "mine" and v.get("saved_by")]
                carries = list(dict.fromkeys(carries))
            else:
                tokens = [v.token for v in (av.versions if av else []) if v.klass == "mine"]
            tokens = list(dict.fromkeys(t for t in tokens if t is not None))
            if not tokens and po.never_published:
                tokens = [None]                              # a draft-only process model has no token to claim
            rows += [{"object_uuid": uuid, "token": t, "name": sel.name, "type": sel.type, "carries": carries}
                     for t in tokens]
        return rows, shared

    async def _v2_ship(
        self, payload: JiraWebhookPayload, report: RunReport, bundle: "EvidenceBundle",
        inventory: dict[str, dict[str, Any]], *, decisions: dict[str, str] | None = None,
    ) -> None:
        """Validate, create the package, then (only after it fully succeeded) claim what went in."""
        decisions = decisions or {}
        selected = {s.uuid: s for s in report.selected}
        if not selected:
            raise ObjectsNotFoundError(
                "v2 found no object to package: nothing is pending and this ticket's, and no object was approved. "
                "See the proposal for what was excluded and why.",
                details={"proposal": report.proposal and report.proposal.get("counts")})
        await self._step_validate(payload, selected, report)
        rows, shared = self._claim_rows(report, bundle, selected, decisions)
        if TIER_CONFIG.independent:
            # Independent tickets: each ticket claims its own versions, and a version another ticket also
            # claimed (overlapping windows of one developer) does not stop this package; the proposal flags it.
            shared = set(shared) | {r["object_uuid"] for r in rows}
        app_uuid = report.application_uuid or ""
        # Another ticket may have claimed one of these since the evidence was read (a person took time to
        # review): refuse before anything is created in Appian.
        ledger = get_ledger(readonly=False)
        clashes = ledger.claim_conflicts(
            app_uuid, report.ticket_id, [(r["object_uuid"], r["token"]) for r in rows if r["object_uuid"] not in shared])
        if clashes:
            raise TicketClaimConflictError(
                "another ticket claimed " + "; ".join(
                    f"{c['object_name'] or c['object_uuid']} (by {c['ticket_id']})" for c in clashes)
                + " while this run was waiting; nothing was packaged or claimed", details=clashes)
        await self._step_package(payload, selected, report)
        self._step_write_claims(report, rows, shared)
        await self._step_check_target_env(payload, report)

    def _step_write_claims(self, report: RunReport, rows: list[dict[str, Any]], shared: set[str]) -> None:
        """Claim in ONE transaction, after createPackage AND addPackageObjects both succeeded."""
        step = self._step(report, "write_claims")
        if not rows:
            step.status = "skipped"
            step.detail = "nothing to claim: no object in the package has unshipped changes of this ticket's"
            step.finished_at = _now()
            return
        try:
            written = get_ledger(readonly=False).write_claims(
                report.application_uuid or "", report.ticket_id, report.run_id, rows, claimed_at=_utcnow(),
                shared=frozenset(shared))
        except ClaimConflictError as exc:
            raise TicketClaimConflictError(
                f"{exc}; the package {report.package_name!r} exists but nothing was claimed", details=exc.conflicts) from exc
        names = sorted({r["name"] or r["object_uuid"] for r in rows})
        step.status = "ok"
        step.detail = f"claimed {written} version(s) of {len(names)} object(s) for {report.ticket_id}"
        step.data = {"claims": [{k: r[k] for k in ("object_uuid", "token", "name", "type", "carries")} for r in rows]}
        step.finished_at = _now()
        report.claims = {"ticket_id": report.ticket_id, "written": written, "objects": names}
        log.info("[%s] %s", report.run_id, step.detail)

    async def _free_package_name(self, app_uuid: str, name: str) -> str:
        """`name`, or `name r2`, `name r3`... the first not already used by a package in this application."""
        taken: set[str] = set()
        offset = 0
        for _ in range(20):
            try:
                page = await self._dev("listPackages", {"appUuid": app_uuid, "limit": 100, "offset": offset})
            except (McpUnavailableError, McpTimeoutError, DryRunViolation):
                raise
            except Exception:  # noqa: BLE001 - a name check is best effort; the duplicate retry in createPackage guards it
                break
            rows = self._rows(page, "items")
            taken |= {str(r.get("name") or "").casefold() for r in rows}
            offset += len(rows)
            total = page.get("total") if isinstance(page, dict) else None
            if not rows or (isinstance(total, int) and offset >= total):
                break
        candidate, n = name, 1
        while candidate.casefold() in taken:
            n += 1
            candidate = f"{name} r{n}"
        return candidate

    def plan_review(self, report: RunReport, body: "ReviewRequest") -> "ReviewPlan":
        """Check a reviewer's decisions against the proposal, and work out the final set. Raises ReviewRejectedError."""
        ctx = report._resume or {}
        proposal = report.proposal or {}
        inventory: dict[str, dict[str, Any]] = ctx.get("inventory", {})
        bundle = ctx["bundle"]
        entries: dict[str, dict[str, Any]] = {}
        for tier in ("auto", "review", "excluded"):
            for e in proposal.get(tier, []):
                if e.get("uuid"):
                    entries.setdefault(e["uuid"], e)
        include = list(dict.fromkeys(body.include))
        exclude = list(dict.fromkeys(body.exclude))
        decisions = dict(body.conflict_decisions)
        conflict_objects = {c["object"]["uuid"]: c["object"].get("name") for c in _blocking_conflicts(proposal)}
        problems: list[str] = []
        unknown = [u for u in include if u not in inventory]
        if unknown:
            problems.append(f"include: not in this application's inventory (an object is never invented): {unknown}")
        not_candidates = [u for u in exclude if u not in entries]
        if not_candidates:
            problems.append(f"exclude: not a candidate of this proposal: {not_candidates}")
        both = sorted(set(include) & set(exclude))
        if both:
            problems.append(f"include and exclude name the same object: {both}")
        stray = [u for u in decisions if u not in conflict_objects]
        if stray:
            problems.append(f"conflict_decisions: these objects have no conflict: {stray}")
        missing = [f"{conflict_objects[u] or u} ({u})" for u in conflict_objects if u not in exclude and u not in decisions]
        if missing:
            problems.append("every conflict needs a decision (bundle, hold or override), or its object excluded; "
                            f"missing: {missing}")
        if problems:
            raise ReviewRejectedError("; ".join(problems), details={"problems": problems})

        pending_uuids = set(bundle.pending.by_uuid())
        plan = ReviewPlan(reviewer=body.reviewer, decisions={u: d for u, d in decisions.items() if u not in exclude})
        selected: dict[str, SelectedObject] = {}
        for e in proposal.get("auto", []):
            if e["uuid"] in exclude:
                continue
            selected[e["uuid"]] = SelectedObject(
                uuid=e["uuid"], name=e["name"], type=e["type"], origin=e["origin"], reason=e["reason"],
                depth=0 if e["origin"] != "dependent" else 1, confidence=e["confidence"], tier="auto",
                signals=e["signals"], change_summary=e["change_summary"])

        def approve(uuid: str, why: str, *, tag: str) -> SelectedObject:
            meta = inventory[uuid]
            base = entries.get(uuid) or {}
            reason = why + ("" if uuid in pending_uuids else "; it has no unshipped changes")
            return SelectedObject(
                uuid=uuid, name=meta.get("name"), type=meta.get("type"), origin="seed", reason=reason, depth=0,
                confidence="high", tier="approved",
                signals=list(base.get("signals") or []) + [{"source": "approved_by", "value": f"{body.reviewer} ({tag})",
                                                            "weight": 1.0}],
                change_summary=base.get("change_summary"))

        for u in include:
            selected[u] = approve(u, f"approved by {body.reviewer}", tag="include")
            plan.included.append(u)
        for u, decision in plan.decisions.items():
            if decision == "hold":
                plan.hold.append(u)
            elif u in inventory:
                selected[u] = approve(u, f"approved by {body.reviewer} ({decision})", tag=decision)
                if decision == "override":
                    plan.overrides.append(u)
        for u in exclude:
            plan.excluded.append({"uuid": u, "name": entries[u].get("name"), "reason": f"excluded by {body.reviewer}"})
        plan.selected = selected
        return plan

    def _review_record(self, report: RunReport, body: "ReviewRequest", plan: "ReviewPlan") -> None:
        report.review = {
            "reviewer": body.reviewer, "at": _now(), "include": plan.included, "exclude": plan.excluded,
            "conflict_decisions": plan.decisions, "held": plan.hold, "overrides": plan.overrides,
        }

    def hold(self, report: RunReport, body: "ReviewRequest", plan: "ReviewPlan") -> None:
        """A `hold` decision ends the run: nothing is validated, packaged or claimed, and the ticket stays unclaimed."""
        step = self._step(report, "review")
        self._review_record(report, body, plan)
        step.status = "warning"
        step.detail = (f"held by {body.reviewer}: {len(plan.hold)} conflicting object(s) held; nothing was claimed "
                       "or packaged and the ticket is unclaimed")
        step.data = report.review
        step.finished_at = _now()
        report.state = "held"
        report.http_status = status.HTTP_200_OK
        report.finished_at = _now()
        report._resume = None
        persist_run(report)                       # only the report is kept now; the saved context is dropped
        log.info("[%s] %s", report.run_id, step.detail)

    def abandon(self, report: RunReport, reviewer: str, note: str | None = None) -> None:
        """A reviewer gives up on a `needs_review` run: it ends `held`; nothing is validated, packaged or claimed."""
        step = self._step(report, "review")
        report.review = {"reviewer": reviewer, "at": _now(), "abandoned": True, "note": note,
                         "include": [], "exclude": [], "conflict_decisions": {}, "held": [], "overrides": []}
        step.status = "warning"
        step.detail = (f"abandoned by {reviewer}" + (f" ({note})" if note else "")
                       + ": nothing was claimed or packaged and the ticket is unclaimed")
        step.data = report.review
        step.finished_at = _now()
        report.state = "held"
        report.http_status = status.HTTP_200_OK
        report.finished_at = _now()
        report._resume = None
        persist_run(report)
        log.info("[%s] %s", report.run_id, step.detail)

    async def resume(self, report: RunReport, body: "ReviewRequest", plan: "ReviewPlan") -> RunReport:
        """Continue a reviewed run: validate, create the package, claim."""
        ctx = report._resume or {}
        payload: JiraWebhookPayload = ctx["payload"]
        report.state = "running"
        report.error = report.error_code = report.http_status = None
        report.finished_at = None
        token = _DRY_RUN.set(False)
        try:
            step = self._step(report, "review")
            self._review_record(report, body, plan)
            report.selected = list(plan.selected.values())
            report.seeds = [s.name or s.uuid for s in report.selected if s.origin == "seed"]
            step.status = "warning" if plan.overrides else "ok"
            step.detail = (f"reviewed by {body.reviewer}: {len(plan.included)} included, {len(plan.excluded)} excluded, "
                           f"{len(plan.decisions)} conflict decision(s)"
                           + (f"; OVERRIDE on {len(plan.overrides)} object(s): other people's saves ship too" if plan.overrides else ""))
            step.data = report.review
            step.finished_at = _now()
            for u in plan.overrides:
                log.warning("[%s] override: %s ships with saves that are not this ticket's; only this ticket's "
                            "versions are claimed", report.run_id, u)
            async with app_lock(report.application_uuid or ""):
                await self._v2_ship(payload, report, ctx["bundle"], ctx["inventory"], decisions=plan.decisions)
        except BaseException as exc:  # noqa: BLE001 - recorded on the run report
            report.state = "failed"
            report.error = str(exc)
            report.error_code = error_code_for(exc)
            report.http_status = http_status_for(exc)
            report.finished_at = _now()
            if report.steps and report.steps[-1].status == "running":
                report.steps[-1].status = "failed"
                report.steps[-1].detail = str(exc)
                report.steps[-1].finished_at = _now()
            log.error("[%s] %s failed after review: %s", report.run_id, report.ticket_id, exc)
            report._resume = None
            persist_run(report)
            raise
        finally:
            _DRY_RUN.reset(token)
        report.state = "succeeded"
        report.http_status = status.HTTP_200_OK
        report.finished_at = _now()
        report._resume = None
        persist_run(report)
        log.info("[%s] %s packaged as %s after review", report.run_id, report.ticket_id, report.package_uuid)
        return report

    # -- Step 3 (inference path): work out the objects from the prose ------- #
    def _step_infer_objects(
        self, payload: JiraWebhookPayload, inventory: dict[str, dict[str, Any]], report: RunReport
    ) -> dict[str, SelectedObject]:
        """Derive the seed objects from the ticket summary and comments.

        Runs only when the ticket named no objects, which is the common case.
        Matching is against this application's inventory, so it can never name
        an object that does not exist.
        """
        step = self._step(report, "infer_objects_from_text")
        text = ticket_text(payload)

        if not text.strip():
            step.status = "failed"
            step.detail = "ticket has no summary or comments to read"
            step.finished_at = _now()
            raise ObjectsNotInferredError(
                "The ticket named no objects and has no text to infer them from. "
                "Add a comment describing what changed, or list the objects explicitly."
            )

        accepted, rejected = infer_objects_from_text(text, inventory)
        hints = detect_type_hints(text)

        if not accepted:
            step.status = "failed"
            step.detail = "no application object matched the ticket text"
            step.data = {
                "text": text,
                "typeHints": sorted(hints),
                "considered": [r.model_dump() for r in rejected],
                "inventory": sorted(
                    (m.get("name") or "") for m in inventory.values() if m.get("name")
                ),
            }
            step.finished_at = _now()
            raise ObjectsNotInferredError(
                "Could not work out which objects the ticket refers to. "
                "Mention an object by name in the comments, or list them explicitly.",
                details={
                    "ticketText": text,
                    "knownObjects": sorted(
                        (m.get("name") or "") for m in inventory.values() if m.get("name")
                    ),
                },
            )

        selected: dict[str, SelectedObject] = {}
        for match in accepted:
            selected[match.uuid] = SelectedObject(
                uuid=match.uuid,
                name=match.name,
                type=match.type,
                origin="inferred",
                reason=match.evidence,
                depth=0,
                confidence=match.confidence,
            )

        report.seeds = [f"(inferred) {m.name}" for m in accepted]
        report.selected = list(selected.values())

        weak = [m for m in accepted if m.confidence == "low"]
        step.status = "warning" if weak else "ok"
        step.detail = "inferred " + ", ".join(
            f"{m.name} ({m.type}, {m.confidence})" for m in accepted
        )
        if weak:
            step.detail += "; low-confidence match, worth a human check"
        step.data = {
            "text": text,
            "typeHints": sorted(hints),
            "matched": [m.model_dump() for m in accepted],
            "considered": [r.model_dump() for r in rejected],
        }
        step.finished_at = _now()
        log.info("[%s] Step 3 (inferred): %s", report.run_id, step.detail)
        return selected

    # -- Step 3: resolve the seeds ------------------------------------------ #
    async def _step_resolve_seeds(
        self, seeds: list[ObjectRef], inventory: dict[str, dict[str, Any]], report: RunReport
    ) -> dict[str, SelectedObject]:
        step = self._step(report, "resolve_seeds")
        selected: dict[str, SelectedObject] = {}
        unresolved: list[UnresolvedSeed] = []

        for ref in seeds:
            try:
                found = await self._resolve_one(ref, inventory)
            except AmbiguousObjectError:
                raise
            except (McpUnavailableError, McpTimeoutError):
                raise
            except (McpToolError, McpError) as exc:
                if _is_not_found(exc):
                    unresolved.append(UnresolvedSeed(requested=ref.label, error=f"not found in Appian: {exc}"))
                    continue
                raise
            if found is None:
                unresolved.append(UnresolvedSeed(requested=ref.label, error="could not be resolved in Appian"))
                continue
            if isinstance(found, UnresolvedSeed):
                unresolved.append(found)
                continue
            selected[found.uuid] = found

        report.selected = list(selected.values())
        report.unresolved = unresolved

        if unresolved:
            step.status = "failed"
            step.detail = f"{len(unresolved)} of {len(seeds)} seed(s) could not be resolved"
            step.finished_at = _now()
            raise ObjectsNotFoundError(
                step.detail, details=[u.model_dump() for u in unresolved]
            )

        step.status = "ok"
        step.detail = "resolved " + ", ".join(f"{s.name or s.uuid} ({s.type})" for s in selected.values())
        step.data = [s.model_dump(exclude_none=True) for s in selected.values()]
        step.finished_at = _now()
        log.info("[%s] Step 3: %s", report.run_id, step.detail)
        return selected

    async def _resolve_one(
        self, ref: ObjectRef, inventory: dict[str, dict[str, Any]]
    ) -> SelectedObject | UnresolvedSeed | None:
        """Resolve one seed reference to a concrete object."""
        if ref.uuid:
            # The application inventory is authoritative: it lists every
            # packageable object in the target app, with its name and type. A
            # UUID that is absent either does not exist or belongs to another
            # application, and neither belongs in this package. Checking it here
            # also avoids five speculative "get" probes per bad UUID.
            known = inventory.get(ref.uuid)
            if known is None and ref.uuid.startswith("{"):
                return await self._unresolved_data_type(ref)
            if known is None:
                probed_type, probed_name = await self._probe_type(ref.uuid)
                if probed_type is None:
                    return UnresolvedSeed(
                        requested=ref.label,
                        error="no such object in Appian (and it is not part of this application)",
                    )
                return UnresolvedSeed(
                    requested=ref.label,
                    error=(
                        f"object exists as {probed_name or 'unnamed'} ({probed_type}) but is not part of "
                        f"the target application, so it cannot be packaged with it"
                    ),
                )
            obj_type = normalize_object_type(ref.type) or known.get("type")
            if obj_type is None:
                return UnresolvedSeed(
                    requested=ref.label, error="object found but its type could not be mapped"
                )
            return SelectedObject(
                uuid=ref.uuid, name=known.get("name"), type=obj_type,
                origin="seed", reason="named in ticket", depth=0,
            )

        # Resolve by display name. Prefer the application's own inventory, so a
        # name that exists in several apps still resolves to the right object.
        # CDTs match by name only when the ticket pins type DATA_TYPE.
        wanted_type = normalize_object_type(ref.type)
        target = (ref.name or "").strip().casefold()
        local = [
            (uuid, meta)
            for uuid, meta in inventory.items()
            if (meta.get("name") or "").strip().casefold() == target
            and (
                meta.get("type") == wanted_type
                if wanted_type
                else meta.get("type") not in NAME_MATCH_EXCLUDED_TYPES
            )
        ]
        if len(local) == 1:
            uuid, meta = local[0]
            return SelectedObject(
                uuid=uuid, name=meta.get("name"), type=meta.get("type"),
                origin="seed", reason="named in ticket", depth=0,
            )
        if len(local) > 1:
            raise AmbiguousObjectError(
                f"{ref.name!r} matches {len(local)} objects in this application; pin it with a uuid or type",
                details=[{"uuid": u, "type": m.get("type")} for u, m in local],
            )

        # Fall back to a global search.
        args: dict[str, Any] = {"query": ref.name, "limit": 50}
        if wanted_type:
            args["types"] = [wanted_type]
        # A plain-text answer is an error, not "no objects named that".
        listing = require_dict(await self._dev("listObjects", args), tool="listObjects", server=DEV_MCP)
        rows = self._rows(listing, "items")
        exact = [r for r in rows if str(r.get("name", "")).strip().casefold() == target]
        if wanted_type:
            exact = [r for r in exact if normalize_object_type(r.get("type")) == wanted_type] or exact
        if not exact:
            near = sorted({str(r.get("name")) for r in rows if r.get("name")})[:5]
            return UnresolvedSeed(
                requested=ref.label,
                error=f"no Appian object named {ref.name!r}" + (f"; similar: {', '.join(near)}" if near else ""),
            )
        if len(exact) > 1:
            raise AmbiguousObjectError(
                f"{ref.name!r} matches {len(exact)} objects; pin it with an explicit uuid or type",
                details=[{"uuid": r.get("uuid"), "type": r.get("type")} for r in exact],
            )
        match = exact[0]
        obj_type = normalize_object_type(match.get("type"))
        if obj_type is None:
            return UnresolvedSeed(
                requested=ref.label, error=f"resolved but could not map type {match.get('type')!r}"
            )
        return SelectedObject(
            uuid=str(match["uuid"]), name=str(match.get("name")), type=obj_type,
            origin="seed", reason="named in ticket", depth=0,
        )

    async def _unresolved_data_type(self, ref: ObjectRef) -> UnresolvedSeed:
        """Explain a `{namespace}Name` seed that is not in the inventory.

        The UUID getters in TYPE_PROBES cannot see data types, so ask the CDT
        getter instead.
        """
        type_ref = ref.uuid or ""
        if type_ref.endswith("?list"):
            return UnresolvedSeed(
                requested=ref.label,
                error="this is the list form of a data type; name the data type itself (without ?list)",
            )
        try:
            data = require_dict(
                await self._dev("getCustomDataType", {"typeReference": type_ref}),
                tool="getCustomDataType", server=DEV_MCP,
            )
        except (McpUnavailableError, McpTimeoutError):
            raise
        except McpUnexpectedResponseError as exc:
            # Not proof the type is absent: say the check could not be made.
            return UnresolvedSeed(requested=ref.label, error=f"could not check this data type in Appian: {exc}")
        except (McpToolError, McpError):
            data = None
        if isinstance(data, dict) and data.get("typeReference"):
            return UnresolvedSeed(
                requested=ref.label,
                error="data type exists but is not part of the target application, so it cannot be packaged with it",
            )
        return UnresolvedSeed(requested=ref.label, error="no such data type in Appian")

    async def _probe_type(self, obj_uuid: str) -> tuple[str | None, str | None]:
        """Try the cheap type-specific getters until one recognizes the UUID.

        Only a dict result counts as a hit. A getter that returns a bare string
        returned an error message rather than an object, and treating that as
        success would resolve a non-existent UUID to whichever type was tried
        first.
        """
        for obj_type, getter in TYPE_PROBES:
            try:
                data = await self._dev(getter, {"uuid": obj_uuid})
            except (McpUnavailableError, McpTimeoutError):
                raise
            except (McpToolError, McpError):
                continue  # wrong type for this UUID, or it does not exist
            if not isinstance(data, dict) or not data.get("uuid"):
                continue
            return obj_type, _localized(data.get("name"))
        return None, None

    # -- Step 4: expand via dependents -------------------------------------- #
    async def _step_expand(
        self,
        payload: JiraWebhookPayload,
        selected: dict[str, SelectedObject],
        inventory: dict[str, dict[str, Any]],
        report: RunReport,
    ) -> dict[str, SelectedObject]:
        """Grow the seed set by following `getObjectDependents`.

        Breadth-first to `expansion_depth`, keeping only objects that live in the
        same application. `getObjectDependents` returns one row per reference
        site, so the same object arrives many times and is de-duplicated here.
        """
        step = self._step(report, "expand_dependencies")
        meta = payload.metadata

        if not meta.expand_dependencies or meta.expansion_depth == 0:
            step.status = "skipped"
            step.detail = "expansion disabled by ticket"
            step.finished_at = _now()
            return selected

        frontier = list(selected.values())
        added: list[SelectedObject] = []
        capped = False
        # Lookups that failed, including plain-text answers. Recorded so a missed
        # dependent is visible on the run instead of looking like "no dependents".
        lookup_failures: list[dict[str, str]] = []

        for depth in range(1, meta.expansion_depth + 1):
            next_frontier: list[SelectedObject] = []
            for parent in frontier:
                try:
                    result = require_dict(
                        await self._dev("getObjectDependents", {"object": parent.uuid}),
                        tool="getObjectDependents", server=DEV_MCP,
                    )
                except (McpUnavailableError, McpTimeoutError):
                    raise
                except (McpToolError, McpError) as exc:
                    log.warning("[%s] dependents lookup failed for %s: %s", report.run_id, parent.uuid, exc)
                    lookup_failures.append(
                        {"uuid": parent.uuid, "name": parent.name or "", "error": str(exc)[:300]}
                    )
                    continue

                for row in self._rows(result, "dependents"):
                    dep_uuid = str(row.get("uuid") or "")
                    if not dep_uuid or dep_uuid in selected:
                        continue
                    if raw_type_token(row.get("type")) in EXPANSION_TYPE_BLOCKLIST:
                        continue
                    if dep_uuid == report.application_uuid:
                        continue
                    if dep_uuid not in inventory:
                        continue  # belongs to another application
                    dep_type = normalize_object_type(row.get("type")) or inventory[dep_uuid].get("type")
                    if dep_type not in PACKAGE_OBJECT_TYPES:
                        continue
                    if len(selected) >= meta.max_objects:
                        capped = True
                        break
                    entry = SelectedObject(
                        uuid=dep_uuid,
                        name=_localized(row.get("name")) or inventory[dep_uuid].get("name"),
                        type=dep_type,
                        origin="dependent",
                        reason=f"references {parent.name or parent.uuid}",
                        depth=depth,
                    )
                    selected[dep_uuid] = entry
                    added.append(entry)
                    next_frontier.append(entry)
                if capped:
                    break
            if capped or not next_frontier:
                break
            frontier = next_frontier

        report.selected = list(selected.values())
        step.status = "warning" if capped or lookup_failures else "ok"
        step.detail = (
            f"added {len(added)} dependent(s): "
            + (", ".join(f"{a.name or a.uuid} ({a.type})" for a in added) or "none")
            + (f"; stopped at max_objects={meta.max_objects}" if capped else "")
            + (
                f"; dependents lookup failed for {len(lookup_failures)} object(s) "
                f"({', '.join(f['name'] or f['uuid'] for f in lookup_failures)}), so their dependents may be missing"
                if lookup_failures else ""
            )
        )
        # `data` is always the list of added dependents, whatever happened.
        # Lookups that failed are reported separately, in `issues`.
        step.data = [a.model_dump(exclude_none=True) for a in added]
        step.issues = lookup_failures or None
        step.finished_at = _now()
        log.info("[%s] Step 4: %s", report.run_id, step.detail)
        return selected

    # -- Step 5: validate --------------------------------------------------- #
    async def _step_validate(
        self, payload: JiraWebhookPayload, selected: dict[str, SelectedObject], report: RunReport
    ) -> None:
        step = self._step(report, "validate_objects")
        broken: list[SelectedObject] = []
        warned: list[SelectedObject] = []

        for item in selected.values():
            try:
                result = await self._dev("validateDesignObject", {"uuid": item.uuid})
            except (McpUnavailableError, McpTimeoutError):
                raise
            except (McpToolError, McpError) as exc:
                item.validation = {"skipped": True, "reason": str(exc)}
                continue
            if not isinstance(result, dict):
                # A plain-text answer is an error message, not a clean result:
                # record the object as not validated, exactly like a failed call.
                item.validation = {"skipped": True, "reason": f"validateDesignObject returned text: {str(result)[:300]}"}
                continue
            item.validation = result
            if item.validation.get("hasErrors"):
                broken.append(item)
            elif item.validation.get("hasWarnings"):
                warned.append(item)

        report.selected = list(selected.values())

        if broken and FAIL_ON_VALIDATION_ERRORS:
            step.status = "failed"
            step.detail = f"{len(broken)} object(s) have validation errors"
            step.finished_at = _now()
            raise ObjectValidationError(
                step.detail,
                details=[
                    {"uuid": o.uuid, "name": o.name, "errors": (o.validation or {}).get("errors")}
                    for o in broken
                ],
            )

        step.status = "warning" if warned else "ok"
        step.detail = f"{len(selected)} object(s) validated" + (
            f"; {len(warned)} with warnings ({', '.join(w.name or w.uuid for w in warned)})" if warned else ""
        )
        step.finished_at = _now()
        log.info("[%s] Step 5: %s", report.run_id, step.detail)

    # -- Step 6: build the package ------------------------------------------ #
    @staticmethod
    def _package_name(payload: JiraWebhookPayload) -> str:
        return PACKAGE_NAME_TEMPLATE.format(
            ticket_id=payload.ticket_id,
            summary=payload.summary or "",
            target_env=payload.metadata.target_env,
            date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        ).strip()

    def _step_package_dry_run(
        self, payload: JiraWebhookPayload, selected: dict[str, SelectedObject], report: RunReport
    ) -> None:
        """Record the package a real run would create, without creating it."""
        step = self._step(report, "create_package")
        objects = [{"uuid": o.uuid, "type": o.type} for o in selected.values() if o.uuid and o.type]
        package_name = self._package_name(payload)
        step.status = "skipped"
        step.detail = (
            f"dry run: package {package_name!r} was not created; "
            f"it would hold {len(objects)} object(s)"
        )
        step.data = {"dry_run": True, "package_name": package_name, "objects": objects}
        step.finished_at = _now()
        log.info("[%s] Step 6: %s", report.run_id, step.detail)

    async def _step_package(
        self, payload: JiraWebhookPayload, selected: dict[str, SelectedObject], report: RunReport
    ) -> None:
        step = self._step(report, "create_package")
        if not report.application_uuid:
            raise ConfigurationError("application was not resolved")

        package_name = self._package_name(payload)
        base_name = package_name
        v2 = picker_mode() == "v2"
        if v2:
            # A rework (the same ticket again) finds its name taken: use " r2", " r3"... and leave older packages alone.
            package_name = await self._free_package_name(report.application_uuid, package_name)
        description = "; ".join(payload.metadata.comments) or f"Created automatically for {payload.ticket_id}."

        attempt = 0
        while True:
            try:
                created = await self._dev(
                    "createPackage",
                    {
                        "name": package_name,
                        "appUuid": report.application_uuid,
                        "description": description[:1000],
                        "ticketLink": f"https://jira.example.com/browse/{payload.ticket_id}",
                    },
                )
                break
            except McpToolError as exc:
                # Legacy runs fail on a taken name as they always did. v2 retries with the next free suffix.
                attempt += 1
                if not v2 or attempt >= 5 or not re.search(r"already|exists|duplicate|in use", str(exc), re.I):
                    raise
                suffix = re.search(r" r(\d+)$", package_name)
                package_name = f"{base_name} r{(int(suffix.group(1)) if suffix else 1) + 1}"
        if not isinstance(created, dict) or not created.get("uuid"):
            raise PackagingError("createPackage returned no package UUID", details=created)

        package_uuid = str(created["uuid"])
        report.package_uuid = package_uuid
        report.package_name = str(created.get("name", package_name))

        objects = [{"uuid": o.uuid, "type": o.type} for o in selected.values() if o.uuid and o.type]
        added = await self._dev("addPackageObjects", {"uuid": package_uuid, "objects": objects})

        # A plain-text answer is an error: never assume the objects were attached.
        if not isinstance(added, dict):
            raise PackagingError(
                f"package {package_uuid} created but addPackageObjects did not confirm the objects: "
                f"{str(added)[:300]}",
                details={"package_uuid": package_uuid, "response": str(added)[:1000]},
            )
        # addPackageObjects reports partial success in the body, not the status.
        if not added.get("success", True) or added.get("failed"):
            raise PackagingError(
                f"package {package_uuid} created but {added.get('failed')} object(s) failed to attach",
                details=added,
            )

        step.status = "ok"
        step.detail = f"package {report.package_name!r} created with {len(objects)} object(s)"
        step.data = {"package": created, "addObjects": added, "objects": objects}
        step.finished_at = _now()
        log.info("[%s] Step 6: %s (%s)", report.run_id, step.detail, package_uuid)

    # -- Step 7: target environment ----------------------------------------- #
    async def _step_check_target_env(self, payload: JiraWebhookPayload, report: RunReport) -> None:
        """Confirm the ticket's target_env is known to the Deployment MCP.

        Advisory only: a package that exists is a useful outcome even if the
        ticket names an environment this orchestrator cannot see.
        """
        step = self._step(report, "check_target_env")
        target = payload.metadata.target_env
        try:
            envs = await self._call(DEPLOY_MCP, "list_environments", {})
        except DryRunViolation:
            raise  # a guard trip is a bug, never an "unavailable" deployment MCP
        except (McpError, WorkflowError) as exc:
            step.status = "skipped"
            step.detail = f"deployment MCP unavailable: {exc}"
            step.finished_at = _now()
            return

        try:
            names = require_environment_names(envs)
        except McpError as exc:
            step.status = "skipped"
            step.detail = f"deployment MCP gave an unusable environment list: {exc}"
            step.finished_at = _now()
            return
        known = any(n.casefold() == target.casefold() for n in names)
        fallback = next((n for n in names if n.casefold() == TARGET_ENV.casefold()), None)
        step.status = "ok" if known else "warning"
        step.detail = (
            f"target_env {target!r} is configured"
            if known
            else f"target_env {target!r} is not in the deployment config (known: {', '.join(names) or 'none'})"
            + (f"; shipped history is tracked against {fallback!r}" if fallback else "")
        )
        step.data = {"environments": names}
        step.finished_at = _now()
        log.info("[%s] Step 7: %s", report.run_id, step.detail)

    # -- helpers ------------------------------------------------------------ #
    @staticmethod
    def _rows(payload: Any, key: str) -> list[dict[str, Any]]:
        """Pull a list of dict rows out of an MCP response shape."""
        if isinstance(payload, dict):
            value = payload.get(key)
            if isinstance(value, list):
                return [r for r in value if isinstance(r, dict)]
            for alt in ("items", "applications", "dependents", "results"):
                value = payload.get(alt)
                if isinstance(value, list):
                    return [r for r in value if isinstance(r, dict)]
            return []
        if isinstance(payload, list):
            return [r for r in payload if isinstance(r, dict)]
        return []


# --------------------------------------------------------------------------- #
# Deployment workflow (on-demand promotion of a finished run's package)
# --------------------------------------------------------------------------- #
def _deploy_terminal_result(poll_result: Any) -> dict[str, Any]:
    """Unwrap a poll_deployment_status response into its inner result dict.

    poll_deployment_status returns {completed, timed_out, elapsed_seconds, result}.
    This returns the inner `result` (the actual deployment record) as a dict,
    or an empty dict if the shape is unexpected.
    """
    if isinstance(poll_result, dict):
        inner = poll_result.get("result")
        if isinstance(inner, dict):
            return inner
        return poll_result
    return {}


# Terminal statuses an export or deployment poll may report. Anything else is
# not understood, and is treated as an error (see PollResponseError).
DEPLOYMENT_POLL_STATUSES = frozenset({
    "COMPLETED",
    "COMPLETED_WITH_ERRORS",
    "COMPLETED_WITH_IMPORT_ERRORS",
    "COMPLETED_WITH_PUBLISH_ERRORS",
    "COMPLETED_WITH_EXPORT_ERRORS",
    "FAILED",
    "REJECTED",
    "PENDING_REVIEW",
})
# An inspection poll ends COMPLETED, or FAILED when the inspection itself broke.
INSPECTION_POLL_STATUSES = frozenset({"COMPLETED", "FAILED"})


def recognised_poll_record(
    poll: Any,
    *,
    tool: str,
    subject: str,
    statuses: frozenset[str],
    allow_error_object: bool = False,
) -> dict[str, Any]:
    """The inner record of a poll answer, or PollResponseError.

    Callers check `timed_out` first (a timeout is a clean failure with its own
    message). This accepts only a JSON object whose record carries a status in
    `statuses`. With `allow_error_object`, an object that is an explicit error
    (`{"error": true, "message": ...}`) is returned as-is for the caller to
    interpret: inspection treats it as "the inspection could not be completed".
    """
    if not isinstance(poll, dict):
        kind = "text" if isinstance(poll, str) else type(poll).__name__
        raise PollResponseError(
            f"{tool} for {subject} returned {kind} instead of a status object: {str(poll)[:300]}",
            details={"response": str(poll)[:1000]},
        )
    if poll.get("completed") is False:
        raise PollResponseError(
            f"{tool} for {subject} returned without completing and without timing out",
            details=poll,
        )
    inner = poll.get("result") if isinstance(poll.get("result"), dict) else poll
    if inner.get("error"):
        if allow_error_object:
            return inner
        raise PollResponseError(
            f"{tool} for {subject} reported an error: {str(inner.get('message', inner))[:300]}",
            details=inner,
        )
    status_text = str(inner.get("status") or "").strip().upper()
    if not status_text:
        raise PollResponseError(f"{tool} for {subject} returned no status", details=poll)
    if status_text not in statuses:
        raise PollResponseError(
            f"{tool} for {subject} returned an unrecognised status {status_text!r}", details=poll
        )
    return inner


def _is_error_status(status_text: str) -> bool:
    """True when a terminal deployment status indicates failure."""
    s = (status_text or "").upper()
    return s in {
        "FAILED",
        "REJECTED",
        "COMPLETED_WITH_ERRORS",
        "COMPLETED_WITH_IMPORT_ERRORS",
        "COMPLETED_WITH_PUBLISH_ERRORS",
        "COMPLETED_WITH_EXPORT_ERRORS",
    }


# Keys an inspection payload might use for the problems/errors collection. The
# clean-case shape is confirmed (summary.problems.totalErrors); the error-case
# detail shape is not fully known, so parsing is deliberately defensive.
_INSPECTION_PROBLEM_KEYS = ("problems", "errors", "issues", "validationErrors")


def summarize_inspection(result: Any) -> dict[str, Any]:
    """Normalize a completed inspection result into a decision-ready summary.

    Returns a dict with:
      - clean: bool            - True only when the inspection ran and found no errors
      - error_count: int       - number of errors reported (best effort)
      - warning_count: int
      - problems: list[dict]    - per-problem detail entries, best effort, each
                                  carrying at least a `message`
      - raw: the original result
      - api_error: str | None   - set when the inspection itself errored (not a
                                  package problem), e.g. APNX-1-4552-005

    Defensive by design: when the error detail cannot be parsed, `clean` is False
    and the raw payload is preserved so the caller can surface it verbatim.
    """
    out: dict[str, Any] = {
        "clean": False,
        "error_count": 0,
        "warning_count": 0,
        "problems": [],
        "raw": result,
        "api_error": None,
    }
    if not isinstance(result, dict):
        out["api_error"] = "inspection returned an unexpected (non-dict) result"
        return out

    # The deployment MCP wraps a REST/API failure as {"error": true, "message": ...}.
    if result.get("error"):
        out["api_error"] = str(result.get("message") or "inspection reported an error")
        return out

    status = str(result.get("status", "")).upper()
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    problems_summary = summary.get("problems") if isinstance(summary.get("problems"), dict) else {}

    error_count = problems_summary.get("totalErrors")
    warning_count = problems_summary.get("totalWarnings")
    out["error_count"] = int(error_count) if isinstance(error_count, int) else 0
    out["warning_count"] = int(warning_count) if isinstance(warning_count, int) else 0

    # Collect the detailed ERROR entries. Appian's real shape nests them at
    # summary.problems.errors (warnings at .warnings), confirmed against a live
    # inspection. `problems` here holds only error-level entries, since those are
    # what drive the auto-fix loop - warnings are advisory and never block.
    problems: list[dict[str, Any]] = []

    def _collect(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    problems.append(item)
                elif item:
                    problems.append({"message": str(item)})

    # Primary: nested error lists inside summary.problems (the real shape).
    for key in ("errors", "validationErrors", "issues"):
        _collect(problems_summary.get(key))
    # Fallbacks for older/alternative shapes: a `problems` (or errors/issues) list
    # living directly on the result or summary rather than nested.
    for key in _INSPECTION_PROBLEM_KEYS:
        value = result.get(key) if key in result else summary.get(key)
        if isinstance(value, list):  # only a bare list; the dict form is handled above
            _collect(value)

    out["problems"] = problems

    # Clean only when the inspection completed and reported zero errors. If the
    # count key was missing but detailed error entries were found, treat as not clean.
    counted_errors = out["error_count"] or len(problems)
    out["error_count"] = out["error_count"] or (len(problems) if problems else 0)
    out["clean"] = status == "COMPLETED" and counted_errors == 0 and out["api_error"] is None
    return out


# A UUID as it appears in Appian problem text: either a plain 8-4-4-4-12 or the
# prefixed design-object form like _a-0000...-_8278.
_UUID_IN_TEXT_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|_[a-z]-[0-9a-zA-Z]+(?:-[0-9a-zA-Z]+)*_\d+"
)

# Fields a problem entry might carry a referenced object's identity in.
_PROBLEM_UUID_FIELDS = ("uuid", "objectUuid", "object_uuid", "referenceUuid", "missingUuid")
_PROBLEM_NAME_FIELDS = ("name", "objectName", "object_name", "referenceName", "missingName")


def extract_missing_refs(problems: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Pull candidate object references (uuid and/or name) out of problem entries.

    Deliberately permissive: the exact inspection-error shape is not verified, so
    this looks at known id/name fields AND regex-scans every string value for a
    UUID. Each returned ref is {uuid?, name?, message}. The caller decides which
    of these actually resolve to real source objects (3-b).
    """
    refs: list[dict[str, str]] = []
    for prob in problems:
        if not isinstance(prob, dict):
            continue
        message = str(
            prob.get("message") or prob.get("errorMessage") or prob.get("warningMessage")
            or prob.get("detail") or prob.get("description") or prob
        )
        ref: dict[str, str] = {"message": message[:400]}

        for f in _PROBLEM_UUID_FIELDS:
            v = prob.get(f)
            if isinstance(v, str) and v.strip():
                ref["uuid"] = v.strip()
                break
        for f in _PROBLEM_NAME_FIELDS:
            v = prob.get(f)
            if isinstance(v, str) and v.strip():
                ref["name"] = v.strip()
                break

        # Fall back to scanning text for a UUID if no explicit field carried one.
        if "uuid" not in ref:
            for value in prob.values():
                if isinstance(value, str):
                    m = _UUID_IN_TEXT_RE.search(value)
                    if m:
                        ref["uuid"] = m.group(0)
                        break
        refs.append(ref)
    return refs


class DeploymentWorkflow:
    """Promotes a finished run's package from the source to the target env.

    Happy path only at this stage (Task 4): export -> poll -> download ->
    deploy -> poll -> results + log. The inspection gate (Task 6) and the
    auto-fix loop (Task 7) slot in between export and deploy later.

    Results are recorded onto the SAME RunReport as packaging, under the
    `deploy_*` fields and `deploy_steps`, so a run carries its whole history.
    """

    def __init__(self, hub: McpHub):
        self.hub = hub

    async def _deploy(self, tool: str, args: dict[str, Any] | None = None, *, timeout: float | None = None) -> Any:
        return await self.hub.call(DEPLOY_MCP, tool, args or {}, timeout=timeout)

    async def _dev(self, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Call the Dev MCP - used by the auto-fix loop to resolve + add objects."""
        return await self.hub.call(DEV_MCP, tool, args or {})

    async def _load_inventory(self, app_uuid: str) -> dict[str, dict[str, Any]]:
        """identifier -> {name, type} for every packageable object in the app.

        Same loader as PackagingWorkflow (truncated types paged, CDTs keyed by
        `typeReference`); used by the auto-fix loop to decide which missing
        references map to real source objects (3-b). An incomplete inventory is
        logged rather than raised: a reference that cannot be mapped is already
        surfaced verbatim and leaves the deploy at needs_attention, which is the
        safe outcome.
        """
        inventory, issues = await load_app_inventory(self._dev, app_uuid)
        if issues:
            log.warning("inventory of %s is incomplete for auto-fix: %s", app_uuid, issues)
        return inventory

    def _step(self, report: RunReport, name: str) -> StepReport:
        step = StepReport(name=name, status="running", started_at=_now())
        report.deploy_steps.append(step)
        return step

    async def _poll(self, deployment_uuid: str, environment: str) -> dict[str, Any]:
        """Poll a deployment to a terminal status on the given environment.

        Leans on the Deployment MCP's own poll_deployment_status (server-side
        loop), giving the outer MCP call a budget a bit beyond the poll timeout.
        """
        poll = await self._deploy(
            "poll_deployment_status",
            {
                "deployment_uuid": deployment_uuid,
                "poll_interval_seconds": DEPLOY_POLL_INTERVAL,
                "max_wait_seconds": DEPLOY_POLL_TIMEOUT,
                "environment": environment,
            },
            timeout=DEPLOY_POLL_TIMEOUT + 60,
        )
        if isinstance(poll, dict) and poll.get("timed_out"):
            raise DeploymentError(
                f"deployment {deployment_uuid} did not reach a terminal status within "
                f"{DEPLOY_POLL_TIMEOUT}s on {environment}",
                details=_deploy_terminal_result(poll),
            )
        # Plain text, no status or an unknown one is an error, never a success.
        return recognised_poll_record(
            poll, tool="poll_deployment_status", subject=f"deployment {deployment_uuid}",
            statuses=DEPLOYMENT_POLL_STATUSES,
        )

    # -- drift check and shipped records (Phase 5b) -------------------------- #
    async def _read_package(self, report: RunReport) -> dict[str, Any]:
        """The newest non-draft version token of every object in the package, read from the source."""
        objects = await package_objects(self._dev, report.package_uuid or "", normalize_object_type)
        return await read_tokens(EvidenceContext(self._dev), objects)

    async def _step_drift_check(self, report: RunReport, accept: set[str]) -> dict[str, Any]:
        """Before the export: has anything in the package been saved since this ticket claimed it?

        A ticket with claims (a v2 run) is checked strictly: a newer version, or one that cannot be
        read, stops the deploy as `needs_attention` unless that object is named in `accept_drift`.
        A run with no claims (a legacy run) has nothing to compare with, so this only takes the read
        that the shipped record is written from, and a failure of it is a warning.
        """
        step = self._step(report, "drift_check")
        app_uuid = report.application_uuid or ""
        claims = get_ledger(readonly=True).claims_of_ticket(app_uuid, report.ticket_id) if app_uuid else []
        claimed: dict[str, list[str | None]] = {}
        for c in claims:
            claimed.setdefault(c.object_uuid, []).append(c.token)
        strict = bool(claimed)
        try:
            pre = await self._read_package(report)
        except (McpUnavailableError, McpTimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001 - bookkeeping must not fail a legacy deploy
            step.status = "warning"
            step.finished_at = _now()
            if strict:
                step.detail = f"the package could not be read to check for drift ({exc}); the deploy is withheld"
                return {"pre": None, "blocked": True, "message": step.detail, "code": "drift_unverifiable"}
            step.detail = f"the package could not be read ({exc}); no shipped record will be written for this deploy"
            return {"pre": None, "blocked": False}
        drift = find_drift(claimed, pre) if strict else []
        blocking = [d for d in drift if d["uuid"] not in accept]
        step.data = {"objects": len(pre), "claimed_objects": len(claimed),
                     "drift": [dict(d, accepted=d["uuid"] in accept) for d in drift]}
        step.finished_at = _now()
        if blocking:
            step.status = "warning"
            listing = "; ".join(f"{d['name'] or d['uuid']}: {d['reason']}" for d in blocking)
            step.detail = (f"{len(blocking)} object(s) changed since packaging, so the deploy is withheld: {listing}. "
                           "Review them, then use 'Deploy anyway' on the board (or deploy again with "
                           "accept_drift listing their uuids)")
            return {"pre": pre, "blocked": True, "message": step.detail, "code": "drift_detected"}
        step.status = "warning" if drift else "ok"
        step.detail = (f"{len(drift)} object(s) changed since packaging; accepted" if drift
                       else f"checked {len(pre)} object(s): nothing in the package changed since it was claimed"
                       if strict else f"read {len(pre)} object(s); this run has no claims to compare with")
        return {"pre": pre, "blocked": False}

    async def _step_post_read(self, report: RunReport, pre: dict[str, Any] | None) -> dict[str, Any] | None:
        """After the export: the same read again. An identical token proves the export held the pre-export version."""
        if pre is None:
            return None
        step = self._step(report, "post_export_read")
        try:
            post = await self._read_package(report)
        except (McpUnavailableError, McpTimeoutError):
            raise
        except Exception as exc:  # noqa: BLE001 - bookkeeping must not fail a deploy
            step.status = "warning"
            step.detail = f"the package could not be re-read after the export ({exc}); no shipped record will be written"
            step.finished_at = _now()
            return None
        changed = [u for u, r in post.items() if u in pre and r.token != pre[u].token]
        step.status = "warning" if changed else "ok"
        step.detail = (f"{len(changed)} object(s) changed during the export" if changed
                       else f"re-read {len(post)} object(s): nothing changed during the export")
        step.finished_at = _now()
        return post

    def _step_record_shipped(
        self, report: RunReport, target_env: str, pre: dict[str, Any] | None, post: dict[str, Any] | None
    ) -> None:
        """After a verified successful deploy: record what shipped. Never fails a deploy that already succeeded."""
        step = self._step(report, "record_shipped")
        step.finished_at = _now()
        if pre is None or post is None or not report.application_uuid:
            step.status = "skipped"
            step.detail = "there is no verified read of the package, so nothing was recorded as shipped (it stays pending)"
            return
        rows, left = verified_rows(pre, post)
        try:
            recorded = get_ledger(readonly=False).ship(
                report.application_uuid, target_env, rows, ticket_id=report.ticket_id, run_id=report.run_id,
                shipped_at=_utcnow(), evidence="export")
        except Exception as exc:  # noqa: BLE001
            step.status = "warning"
            step.detail = f"the deploy succeeded but the shipped record could not be written: {exc}"
            log.error("[%s] %s", report.run_id, step.detail)
            return
        step.status = "warning" if left else "ok"
        step.detail = (f"recorded {recorded} object(s) as shipped to {target_env}"
                       + (f"; {len(left)} left pending because they could not be verified" if left else ""))
        step.data = {"recorded": [{"uuid": r["object_uuid"], "name": r["name"], "token": r["token"]} for r in rows],
                     "left_pending": left}
        for item in left:
            log.warning("[%s] not recorded as shipped: %s: %s", report.run_id, item["name"] or item["uuid"], item["reason"])

    async def run(
        self, report: RunReport, target_env: str, *, inspect_first: bool = True, accept_drift: Any = ()
    ) -> RunReport:
        """Promote report.package_uuid from SOURCE_ENV to target_env.

        When `inspect_first` is set (the default), the package is inspected on the
        target before deploying. On a clean inspection the deploy proceeds.

        When inspection reports errors, the auto-fix loop runs: missing-object
        references are parsed from the problems, resolved against the SOURCE
        application inventory, and the fixable ones added to the package; the
        package is then re-exported and re-inspected. This repeats up to
        DEPLOY_MAX_FIX_ITERATIONS times. The loop stops - ending in
        `deploy_state="needs_attention"` without deploying and without raising -
        when an error cannot be mapped to a real source object (3-b), when a pass
        adds nothing new (fixed point), or when the iteration cap is reached.
        """
        report.deploy_state = "running"
        report.deploy_target_env = target_env
        report.deploy_started_at = _now()
        report.deploy_error = None
        report.deploy_error_code = None
        try:
            drift = await self._step_drift_check(report, set(accept_drift or ()))
            if drift["blocked"]:
                # A controlled stop, like an unresolved inspection: nothing was exported or deployed.
                report.deploy_state = "needs_attention"
                report.deploy_error = drift["message"]
                report.deploy_error_code = drift["code"]
                report.deploy_finished_at = _now()
                log.warning("[%s] %s", report.run_id, drift["message"])
                return report

            export_uuid = await self._step_export(report)
            package_path = await self._step_download(report, export_uuid)

            if inspect_first:
                package_path = await self._inspect_and_autofix(report, target_env, package_path)
                if package_path is None:
                    # Inspection errors could not be auto-resolved. Controlled
                    # stop (not a failure): the package exists, just not deployed.
                    report.deploy_state = "needs_attention"
                    report.deploy_finished_at = _now()
                    log.warning("[%s] inspection unresolved; deploy withheld (needs_attention)", report.run_id)
                    return report

            post = await self._step_post_read(report, drift["pre"])
            await self._step_deploy(report, target_env, package_path)
            self._step_record_shipped(report, target_env, drift["pre"], post)
        except BaseException as exc:  # noqa: BLE001 - recorded on the run report
            # An unreadable poll answer proves neither success nor failure (the
            # deploy may have run), so it ends needs_attention, not failed.
            report.deploy_state = "needs_attention" if isinstance(exc, PollResponseError) else "failed"
            report.deploy_error = str(exc)
            report.deploy_error_code = error_code_for(exc)
            report.deploy_finished_at = _now()
            if report.deploy_steps and report.deploy_steps[-1].status == "running":
                report.deploy_steps[-1].status = "failed"
                report.deploy_steps[-1].detail = str(exc)
                report.deploy_steps[-1].finished_at = _now()
            log.error("[%s] deploy failed: %s", report.run_id, exc)
            raise
        report.deploy_state = "succeeded"
        report.deploy_finished_at = _now()
        log.info("[%s] deployed %s to %s as %s", report.run_id, report.package_uuid, target_env, report.deploy_uuid)
        return report

    async def _inspect_and_autofix(
        self, report: RunReport, target_env: str, package_path: str
    ) -> str | None:
        """Inspect; on errors, try to add missing source objects and re-inspect.

        Returns the package file path to deploy when the inspection is clean, or
        None when the errors could not be resolved (caller sets needs_attention).
        Up to DEPLOY_MAX_FIX_ITERATIONS fix passes follow the first inspection.
        """
        inventory: dict[str, dict[str, Any]] | None = None

        for attempt in range(DEPLOY_MAX_FIX_ITERATIONS + 1):
            summary = await self._step_inspect(report, target_env, package_path)
            if summary["clean"]:
                return package_path

            # An inspection the result of which we cannot read is not fixable.
            if summary["api_error"]:
                return None
            if attempt >= DEPLOY_MAX_FIX_ITERATIONS:
                return None  # out of fix passes; surface remaining errors

            # Load the source inventory once, lazily.
            if inventory is None:
                if not report.application_uuid:
                    return None  # cannot resolve without the source application
                inventory = await self._load_inventory(report.application_uuid)

            added = await self._step_autofix(report, summary, inventory)
            if not added:
                return None  # nothing fixable -> surface the errors (3-b)

            # Re-export with the enlarged package, then loop to re-inspect.
            export_uuid = await self._step_export(report)
            package_path = await self._step_download(report, export_uuid)

        return None

    async def _step_autofix(
        self, report: RunReport, summary: dict[str, Any], inventory: dict[str, dict[str, Any]]
    ) -> list[dict[str, str]]:
        """Resolve missing refs against source inventory and add them to the package.

        An error is fixable only when the missing object it names resolves to a
        real object in the SOURCE application inventory that is not already in the
        package (3-b). Returns the list of objects actually added (empty = nothing
        could be fixed).
        """
        step = self._step(report, "autofix_add_objects")
        refs = extract_missing_refs(summary.get("problems") or [])

        # Which objects are already in the package? Track by uuid across passes.
        already = {o.uuid for o in report.selected if o.uuid}

        to_add: dict[str, dict[str, str]] = {}
        unresolved: list[dict[str, str]] = []
        for ref in refs:
            resolved = self._resolve_ref_in_inventory(ref, inventory)
            if resolved is None:
                unresolved.append(ref)
                continue
            uuid, meta = resolved
            if uuid in already or uuid in to_add:
                continue
            to_add[uuid] = {"uuid": uuid, "type": meta.get("type", ""), "name": meta.get("name") or ""}

        step.data = {
            "problems": summary.get("problems"),
            "refs": refs,
            "resolved": list(to_add.values()),
            "unresolved": unresolved,
        }

        if not to_add:
            step.status = "warning"
            step.detail = "no missing object resolved to a real source object; nothing to add"
            step.finished_at = _now()
            log.warning("[%s] Deploy step autofix: %s", report.run_id, step.detail)
            return []

        objects = [{"uuid": o["uuid"], "type": o["type"]} for o in to_add.values() if o["type"]]
        result = await self._dev("addPackageObjects", {"uuid": report.package_uuid, "objects": objects})
        if not isinstance(result, dict):
            # A plain-text answer is an error: never assume the fix was applied.
            step.status = "failed"
            step.detail = f"addPackageObjects did not confirm the objects: {str(result)[:300]}"
            step.finished_at = _now()
            raise DeploymentError(step.detail, details={"response": str(result)[:1000]})
        if result.get("error") or result.get("failed"):
            step.status = "failed"
            step.detail = f"addPackageObjects reported a problem: {result.get('message') or result.get('failed')}"
            step.finished_at = _now()
            raise DeploymentError(step.detail, details=result)

        # Reflect the added objects on the run so later passes and the UI see them.
        for o in to_add.values():
            report.selected.append(
                SelectedObject(uuid=o["uuid"], name=o["name"] or None, type=o["type"] or None,
                               origin="dependent", reason="added by deploy auto-fix (missing precedent)", depth=0)
            )

        names = ", ".join(o["name"] or o["uuid"] for o in to_add.values())
        step.status = "ok"
        step.detail = f"added {len(to_add)} missing object(s): {names}"
        if unresolved:
            step.detail += f"; {len(unresolved)} problem(s) not mappable to source objects"
        step.finished_at = _now()
        log.info("[%s] Deploy step autofix: %s", report.run_id, step.detail)
        return list(to_add.values())

    @staticmethod
    def _resolve_ref_in_inventory(
        ref: dict[str, str], inventory: dict[str, dict[str, Any]]
    ) -> tuple[str, dict[str, Any]] | None:
        """Map a missing-object ref to a real source object, or None (3-b).

        Prefer an exact UUID hit; fall back to a unique case-insensitive name
        match. A name that matches several objects is treated as unresolved
        rather than guessed.
        """
        uuid = ref.get("uuid")
        if uuid and uuid in inventory:
            return uuid, inventory[uuid]

        name = (ref.get("name") or "").strip().casefold()
        if name:
            matches = [
                (u, m)
                for u, m in inventory.items()
                if (m.get("name") or "").strip().casefold() == name
                and m.get("type") not in NAME_MATCH_EXCLUDED_TYPES
            ]
            if len(matches) == 1:
                return matches[0]
        return None

    # -- Export from source ------------------------------------------------- #
    async def _step_export(self, report: RunReport) -> str:
        step = self._step(report, "export_package")
        if not report.package_uuid:
            raise ConfigurationError("run has no package_uuid to export")

        name = f"{report.ticket_id} export to {report.deploy_target_env}"[:255]
        created = await self._deploy(
            "export_package",
            {
                "uuids": [report.package_uuid],
                "export_type": "package",
                "name": name,
                "description": f"Automated export of {report.package_name or report.package_uuid}",
                "environment": SOURCE_ENV,
            },
        )
        # Record the raw response before validating, so a failure is diagnosable.
        step.data = {"created": created}
        if isinstance(created, dict) and created.get("error"):
            raise DeploymentError(f"export_package failed: {created.get('message', created)}", details=created)
        if not isinstance(created, dict) or not created.get("uuid"):
            raise DeploymentError("export_package did not return a deployment UUID", details=created)

        export_uuid = str(created["uuid"])
        report.export_uuid = export_uuid

        terminal = await self._poll(export_uuid, SOURCE_ENV)
        export_status = str(terminal.get("status", ""))
        if _is_error_status(export_status):
            raise DeploymentError(f"export finished with status {export_status!r}", details=terminal)

        step.status = "ok"
        step.detail = f"exported package from {SOURCE_ENV} (status {export_status or 'COMPLETED'})"
        step.data = {"export_uuid": export_uuid, "created": created, "terminal": terminal}
        step.finished_at = _now()
        log.info("[%s] Deploy step export: %s (%s)", report.run_id, step.detail, export_uuid)
        return export_uuid

    # -- Download the exported package zip ---------------------------------- #
    async def _step_download(self, report: RunReport, export_uuid: str) -> str:
        step = self._step(report, "download_exported_package")
        # Force a .zip filename: the export URL can end in "package-zip" (no
        # extension), and deploy_package infers the multipart content type from
        # the name - without ".zip" the target rejects it (APNX-1-4552-019).
        result = await self._deploy(
            "download_exported_package",
            {
                "deployment_uuid": export_uuid,
                "filename": f"{export_uuid}.zip",
                "environment": SOURCE_ENV,
            },
        )
        if not isinstance(result, dict) or result.get("error") or not result.get("file_path"):
            raise DeploymentError("could not download the exported package", details=result)

        file_path = str(result["file_path"])
        step.status = "ok"
        step.detail = f"downloaded exported package ({result.get('file_size_bytes', '?')} bytes)"
        step.data = {"file_path": file_path, "file_size_bytes": result.get("file_size_bytes")}
        step.finished_at = _now()
        log.info("[%s] Deploy step download: %s", report.run_id, file_path)
        return file_path

    # -- Inspect on target (gate before deploy) ----------------------------- #
    async def _step_inspect(self, report: RunReport, target_env: str, package_path: str) -> dict[str, Any]:
        """Inspect the package on the target. Return the inspection summary dict.

        A clean inspection has summary["clean"] True and the deploy proceeds. Any
        errors, or an inspection the result of which cannot be read, have
        summary["clean"] False; the caller runs the auto-fix loop or withholds
        the deploy. The problems are recorded on the step and the run's
        inspection_uuid is set.
        """
        step = self._step(report, "inspect_package")
        created = await self._deploy(
            "inspect_package",
            {"package_file_path": package_path, "environment": target_env},
        )
        step.data = {"created": created}
        if isinstance(created, dict) and created.get("error"):
            raise DeploymentError(f"inspect_package failed: {created.get('message', created)}", details=created)
        if not isinstance(created, dict) or not created.get("uuid"):
            raise DeploymentError("inspect_package did not return an inspection UUID", details=created)

        inspection_uuid = str(created["uuid"])
        report.inspection_uuid = inspection_uuid

        poll = await self._deploy(
            "poll_inspection_status",
            {
                "inspection_uuid": inspection_uuid,
                "poll_interval_seconds": DEPLOY_POLL_INTERVAL,
                "max_wait_seconds": DEPLOY_POLL_TIMEOUT,
                "environment": target_env,
            },
            timeout=DEPLOY_POLL_TIMEOUT + 60,
        )
        if isinstance(poll, dict) and poll.get("timed_out"):
            raise DeploymentError(
                f"inspection {inspection_uuid} did not finish within {DEPLOY_POLL_TIMEOUT}s on {target_env}",
                details=_deploy_terminal_result(poll),
            )
        # An explicit error object stays readable (summarize_inspection reports it
        # as api_error); plain text or an unknown status is a PollResponseError.
        result = recognised_poll_record(
            poll, tool="poll_inspection_status", subject=f"inspection {inspection_uuid}",
            statuses=INSPECTION_POLL_STATUSES, allow_error_object=True,
        )
        summary = summarize_inspection(result)
        step.data = {"inspection_uuid": inspection_uuid, "summary": summary, "result": result}

        if summary["clean"]:
            step.status = "ok"
            step.detail = (
                f"inspection clean ({summary['warning_count']} warning(s))"
                if summary["warning_count"]
                else "inspection clean, no problems"
            )
            step.finished_at = _now()
            log.info("[%s] Deploy step inspect: %s", report.run_id, step.detail)
            return summary

        # Not clean: record the reason. The caller decides whether to auto-fix.
        step.status = "warning"
        if summary["api_error"]:
            step.detail = f"inspection could not be completed: {summary['api_error']}"
        else:
            step.detail = (
                f"inspection found {summary['error_count']} error(s), "
                f"{summary['warning_count']} warning(s)"
            )
        step.finished_at = _now()
        log.warning("[%s] Deploy step inspect: %s", report.run_id, step.detail)
        return summary

    # -- Deploy to target --------------------------------------------------- #
    async def _step_deploy(self, report: RunReport, target_env: str, package_path: str) -> None:
        step = self._step(report, "deploy_package")
        name = f"{report.ticket_id} deploy to {target_env}"[:255]
        created = await self._deploy(
            "deploy_package",
            {
                "name": name,
                "package_file_path": package_path,
                "description": f"Automated deploy of {report.package_name or report.package_uuid}",
                "environment": target_env,
            },
        )
        step.data = {"created": created}
        if isinstance(created, dict) and created.get("error"):
            raise DeploymentError(f"deploy_package failed: {created.get('message', created)}", details=created)
        if not isinstance(created, dict) or not created.get("uuid"):
            raise DeploymentError("deploy_package did not return a deployment UUID", details=created)

        deploy_uuid = str(created["uuid"])
        report.deploy_uuid = deploy_uuid

        terminal = await self._poll(deploy_uuid, target_env)
        deploy_status = str(terminal.get("status", ""))

        # Fetch the log regardless of outcome - it is the most useful artifact.
        try:
            log_text = await self._deploy(
                "get_deployment_log", {"deployment_uuid": deploy_uuid, "environment": target_env}
            )
            report.deploy_log = log_text if isinstance(log_text, str) else json.dumps(log_text)
        except (McpError, WorkflowError) as exc:
            report.deploy_log = f"(could not fetch deployment log: {exc})"

        step.data = {"deploy_uuid": deploy_uuid, "created": created, "terminal": terminal}

        if _is_error_status(deploy_status):
            step.status = "failed"
            step.detail = f"deploy finished with status {deploy_status!r}"
            step.finished_at = _now()
            raise DeploymentError(f"deploy finished with status {deploy_status!r}", details=terminal)

        step.status = "ok"
        step.detail = f"deployed to {target_env} (status {deploy_status or 'COMPLETED'})"
        step.finished_at = _now()
        log.info("[%s] Deploy step deploy: %s (%s)", report.run_id, step.detail, deploy_uuid)


# --------------------------------------------------------------------------- #
# App wiring
# --------------------------------------------------------------------------- #
# MCP_CONFIG_PATHS lets this point at an alternative mcp.json - for example an
# offline stub - without touching the workspace IDE config.
_config_paths = [p for p in os.getenv("MCP_CONFIG_PATHS", "").split(os.pathsep) if p.strip()]
hub = McpHub.from_config_files(_config_paths or None)
store = RunStore()
workflow = PackagingWorkflow(hub)
deployment = DeploymentWorkflow(hub)
_background: set[asyncio.Task] = set()  # strong refs so tasks are not garbage collected


# --------------------------------------------------------------------------- #
# Persisting runs: a run waiting for review survives a restart
# --------------------------------------------------------------------------- #
# What a reviewed run still needs from its evidence is small: which versions are pending (and whether the
# object was never published) and how each was attributed. That, the ticket payload and the application
# inventory are stored with the report; the full evidence is not.
def _slim_bundle(bundle: Any) -> dict[str, Any]:
    return {
        "pending": {u: {"tokens": [v.token for v in o.pending], "never_published": bool(getattr(o, "never_published", False))}
                    for u, o in bundle.pending.by_uuid().items()},
        "attribution": {u: [{"token": v.token, "klass": v.klass} for v in o.versions]
                        for u, o in bundle.attribution.by_uuid().items()},
    }


def _unslim_bundle(data: dict[str, Any]) -> Any:
    from types import SimpleNamespace as NS

    pending = {u: NS(pending=[NS(token=t) for t in o["tokens"]], never_published=o["never_published"])
               for u, o in data.get("pending", {}).items()}
    attributed = {u: NS(versions=[NS(token=v["token"], klass=v["klass"]) for v in vs])
                  for u, vs in data.get("attribution", {}).items()}
    return NS(pending=NS(by_uuid=lambda: pending), attribution=NS(by_uuid=lambda: attributed), restored=True)


def persist_run(report: "RunReport") -> None:
    """Keep this run in the ledger. A dry run writes nothing. Never raises: a run must not fail over bookkeeping."""
    if report.dry_run or picker_mode() != "v2":
        return                                     # off and shadow modes write exactly what they always did
    try:
        context = None
        if report.state == "needs_review" and report._resume is not None:
            ctx = report._resume
            context = json.dumps({
                "payload": ctx["payload"].model_dump(mode="json"), "inventory": ctx["inventory"],
                "bundle": _slim_bundle(ctx["bundle"])}, default=str)
        get_ledger(readonly=False).save_run(
            report.run_id, report.ticket_id, report.state, json.dumps(report.model_dump(mode="json"), default=str),
            context, saved_at=_utcnow())
    except Exception as exc:  # noqa: BLE001
        log.warning("[%s] the run could not be saved to the ledger: %s", report.run_id, exc)


def load_persisted_runs(limit: int = 200) -> int:
    """At start-up: put saved runs back in the run store. A waiting run gets its review context back.

    Never creates the ledger file. Returns the number of runs restored.
    """
    if not Path(PICKER_DB_PATH).exists():
        return 0
    try:
        rows = get_ledger(readonly=False).load_runs(limit)
    except Exception as exc:  # noqa: BLE001
        log.warning("saved runs could not be read from the ledger: %s", exc)
        return 0
    restored = 0
    for row in rows:
        try:
            report = RunReport.model_validate(json.loads(row["report_json"]))
            if report.state == "needs_review" and row["context_json"]:
                ctx = json.loads(row["context_json"])
                report._resume = {
                    "payload": JiraWebhookPayload.model_validate(ctx["payload"]),
                    "inventory": ctx["inventory"], "bundle": _unslim_bundle(ctx["bundle"])}
            elif report.state in ("running", "queued"):
                report.state = "failed"
                report.error = "the orchestrator restarted while this run was in progress"
                report.error_code = "interrupted_by_restart"
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the rest
            log.warning("saved run %s could not be restored: %s", row.get("run_id"), exc)
            continue
        store.restore(report)
        restored += 1
    if restored:
        log.info("restored %d run(s) from the ledger (%d waiting for review)", restored,
                 sum(1 for r in store.list(limit) if r.state == "needs_review"))
    return restored


@asynccontextmanager
async def lifespan(app: FastAPI):
    if PUBLIC_MODE and not WEBHOOK_TOKEN:
        # Raising here makes uvicorn abort startup: never serve a public tunnel without a token.
        raise RuntimeError("PUBLIC_MODE is on but JIRA_WEBHOOK_TOKEN is not set; refusing to start.")
    load_persisted_runs()
    _init_console_config()                        # before the MCP servers start: it sets the Deployment MCP env
    if not WEBHOOK_TOKEN:
        log.warning(
            "JIRA_WEBHOOK_TOKEN is not set: every route accepts unauthenticated requests. "
            "Set it (and send X-Webhook-Token) before exposing this server beyond localhost."
        )
    elif PUBLIC_MODE:
        log.info("PUBLIC_MODE: every route requires X-Webhook-Token; the OpenAPI docs are off")
    if AUTOSTART_MCP:
        log.info("Starting MCP servers: %s, %s", DEV_MCP, DEPLOY_MCP)
        results = await hub.start([DEV_MCP, DEPLOY_MCP])
        for name, err in results.items():
            log.info("  %s: %s", name, "connected" if err is None else f"UNAVAILABLE - {err}")
    else:
        log.info("MCP_AUTOSTART is off; call POST /mcp/connect when ready")
    try:
        yield
    finally:
        log.info("Shutting down MCP servers")
        await hub.stop()


# Declared as a security scheme, so the OpenAPI docs offer an "Authorize" box for the header.
_TOKEN_HEADER = APIKeyHeader(
    name="X-Webhook-Token", auto_error=False, description="The shared secret (JIRA_WEBHOOK_TOKEN)")


async def require_token(provided: str | None = Security(_TOKEN_HEADER)) -> None:
    """Applied to every route: X-Webhook-Token must equal JIRA_WEBHOOK_TOKEN (constant-time compare).

    The same 401 for a missing and a wrong token, so a caller learns nothing about which it was. Without a
    token configured the check is off (localhost use only; PUBLIC_MODE refuses to start in that case).
    """
    if WEBHOOK_TOKEN is None:
        return
    # Compare bytes: compare_digest raises TypeError on non-ASCII str, and a header may carry any latin-1.
    if provided is None or not secrets.compare_digest(provided.encode("utf-8"), WEBHOOK_TOKEN.encode("utf-8")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or missing X-Webhook-Token")


app = FastAPI(
    title="Appian Jira Deployment Orchestrator",
    description="Jira webhook -> dependency-expanded Appian packaging, driven over MCP.",
    version="2.0.0",
    lifespan=lifespan,
    dependencies=[Depends(require_token)],          # every route, present and future
    docs_url=None if PUBLIC_MODE else "/docs",
    redoc_url=None if PUBLIC_MODE else "/redoc",
    openapi_url=None if PUBLIC_MODE else "/openapi.json",
)


@app.exception_handler(RequestValidationError)
async def _validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's 422, except that /config errors never echo the submitted values (they may hold an API key)."""
    errors = exc.errors()
    if request.url.path.startswith("/config"):
        errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in errors]
    return JSONResponse(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, content={"detail": jsonable_encoder(errors)})


@app.post(
    "/webhook/jira",
    responses={
        200: {"description": "Received, but the status is not the trigger status"},
        202: {"description": "Packaging workflow accepted and running in the background"},
        401: {"description": "Bad webhook token"},
        409: {"description": "An object or application name matched more than one object"},
        422: {"description": "Payload invalid, application/object missing, or validation failed"},
        502: {"description": "An Appian MCP tool failed"},
        503: {"description": "An Appian MCP server is not connected"},
        504: {"description": "An Appian MCP tool timed out"},
    },
)
async def jira_webhook(
    payload: JiraWebhookPayload,
    request: Request,
    sync: bool = Query(False, description="Run the workflow inline and return its terminal status code"),
    dry_run: bool = Query(
        False,
        description="Pick and validate objects but create no package. Only read-only Dev MCP tools are called.",
    ),
):
    """Receive a Jira status-change event and package Appian objects when ready."""
    log.info(
        "Webhook: %s status=%r seeds=%d app=%s target=%s dry_run=%s",
        payload.ticket_id,
        payload.status,
        len(payload.metadata.appian_objects_to_package),
        payload.metadata.application_name or payload.metadata.application_uuid or "default",
        payload.metadata.target_env,
        dry_run,
    )

    if payload.is_in_progress:
        return await record_in_progress(payload, dry_run=dry_run)

    if not payload.is_trigger:
        return JSONResponse(
            status_code=status.HTTP_200_OK,
            content=WebhookIgnored(
                ticket_id=payload.ticket_id,
                received_status=payload.status,
                trigger_status=TRIGGER_STATUS,
                message=f"No action: packaging runs only on status {TRIGGER_STATUS!r}.",
            ).model_dump(),
        )

    report = RunReport(
        run_id=uuid_lib.uuid4().hex[:12],
        ticket_id=payload.ticket_id,
        jira_status=payload.status,
        target_env=payload.metadata.target_env,
        dry_run=dry_run,
    )
    await store.create(report)

    if sync:
        try:
            await workflow.run(payload, report, dry_run=dry_run)
        except BaseException as exc:  # noqa: BLE001 - mapped onto a status code
            return JSONResponse(
                status_code=http_status_for(exc),
                content={
                    "action": "failed",
                    "error_code": error_code_for(exc),
                    "error": str(exc),
                    "details": getattr(exc, "details", None),
                    "run": report.model_dump(),
                },
            )
        return JSONResponse(status_code=status.HTTP_200_OK, content={"action": "completed", "run": report.model_dump()})

    task = asyncio.create_task(_run_detached(payload, report, dry_run=dry_run), name=f"pkg:{report.run_id}")
    _background.add(task)
    task.add_done_callback(_background.discard)

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content=WebhookAccepted(
            run_id=report.run_id,
            ticket_id=payload.ticket_id,
            status_url=str(request.url_for("get_run", run_id=report.run_id)),
            message=(
                f"Dry run started for {payload.ticket_id}; no package will be created."
                if dry_run
                else f"Packaging workflow started for {payload.ticket_id}."
            ),
        ).model_dump(),
    )


async def record_in_progress(payload: JiraWebhookPayload, *, dry_run: bool) -> JSONResponse:
    """Handle a ticket moving to In Progress: start its work window.

    Records an `inflight` row and a snapshot of `{uuid: lastModifiedOn}` for the
    application, then answers 200. At Ready for Test, objects whose
    `lastModifiedOn` moved since the snapshot are the ticket's changed set. A
    failed snapshot is reported in the response but does not fail the event: the
    row is still recorded and the clock window is the fallback.

    A dry-run request records nothing and calls nothing.
    """
    meta = payload.metadata
    raw_developers = meta.developers or ([meta.assignee] if meta.assignee else [])
    developers = map_developers(raw_developers, EVIDENCE_CONFIG)
    unmapped = [d.jira for d in developers if not d.appian]
    body: dict[str, Any] = {
        "action": "in_progress_recorded",
        "ticket_id": payload.ticket_id,
        "developers": [{"jira": d.jira, "appian": d.appian} for d in developers],
        "unmapped_developers": unmapped,
    }
    if dry_run:
        body.update(action="in_progress_dry_run", message="Dry run: nothing was recorded.")
        return JSONResponse(status_code=status.HTTP_200_OK, content=body)

    try:
        app_uuid, app_name = await workflow.resolve_application_ref(payload)
    except BaseException as exc:  # noqa: BLE001 - mapped onto a status code
        return JSONResponse(
            status_code=http_status_for(exc),
            content={"action": "failed", "error_code": error_code_for(exc), "error": str(exc), "ticket_id": payload.ticket_id},
        )

    env, env_note = await resolve_ledger_env(workflow._call, meta.target_env)
    if env_note:
        log.info("In Progress for %s: %s", payload.ticket_id, env_note)
    ledger = get_ledger(readonly=False)
    configured = EVIDENCE_CONFIG.baseline_for(app_uuid, app_name)
    if configured is not None:
        ledger.seed_baseline_if_absent(app_uuid, env, configured)
    started_at = parse_ts(payload.timestamp) or _utcnow()
    ledger.record_in_progress(
        payload.ticket_id, app_uuid,
        assignee=meta.assignee or (raw_developers[0] if raw_developers else None),
        appian_user=next((d.appian for d in developers if d.appian), None),
        developers=[{"jira": d.jira, "appian": d.appian} for d in developers],
        started_at=started_at,
    )

    snapshot: dict[str, Any]
    taken_at = _utcnow()
    try:
        objects = await take_snapshot(EvidenceContext(workflow._dev), app_uuid)
        ledger.save_snapshot(payload.ticket_id, app_uuid, taken_at, objects)
        snapshot = {"status": "stored", "objects": len(objects), "taken_at": taken_at.isoformat()}
    except Exception as exc:  # noqa: BLE001 - the event itself was recorded
        log.warning("[%s] In Progress snapshot failed: %s", payload.ticket_id, exc)
        snapshot = {"status": "failed", "error": str(exc)[:300]}

    body.update(application_uuid=app_uuid, started_at=started_at.isoformat(), snapshot=snapshot)
    log.info("In Progress recorded for %s (%s); snapshot %s", payload.ticket_id, app_name or app_uuid, snapshot["status"])
    return JSONResponse(status_code=status.HTTP_200_OK, content=body)


async def _run_detached(payload: JiraWebhookPayload, report: RunReport, *, dry_run: bool = False) -> None:
    """Background entry point: failures live on the run report, not the response."""
    try:
        await workflow.run(payload, report, dry_run=dry_run)
    except BaseException:  # noqa: BLE001 - already recorded by workflow.run
        log.warning("[%s] run finished with state=%s (%s)", report.run_id, report.state, report.error_code)


async def _deploy_detached(
    report: RunReport, target_env: str, inspect_first: bool, accept_drift: list[str] | None = None
) -> None:
    """Background entry point for a deploy: failures live on the run report."""
    try:
        try:
            await deployment.run(report, target_env, inspect_first=inspect_first,
                                 **({"accept_drift": accept_drift} if accept_drift else {}))
        finally:
            persist_run(report)
    except BaseException:  # noqa: BLE001 - already recorded by deployment.run
        log.warning(
            "[%s] deploy finished with deploy_state=%s (%s)",
            report.run_id, report.deploy_state, report.deploy_error_code,
        )


@app.post(
    "/runs/{run_id}/deploy",
    responses={
        200: {"description": "Deploy ran inline (sync) and finished"},
        202: {"description": "Deploy accepted and running in the background"},
        404: {"description": "No such run"},
        409: {"description": "Run has no package, or a deploy is already running"},
        422: {"description": "Run did not succeed, or target_env is unknown"},
        502: {"description": "An Appian MCP tool failed"},
        503: {"description": "The Deployment MCP is not connected"},
        504: {"description": "A deployment timed out"},
    },
)
async def deploy_run(
    run_id: str,
    body: DeployRequest,
    request: Request,
    sync: bool = Query(False, description="Run the deploy inline and return its terminal status code"),
):
    """Promote a finished run's package from the source env to `target_env`."""
    report = store.get(run_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run {run_id!r}")

    # The run must have produced a package to deploy.
    if report.dry_run:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Run {run_id!r} was a dry run and created no package. Run it again without dry_run to deploy.",
        )
    if report.state != "succeeded" or not report.package_uuid:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Run {run_id!r} has no deployable package (state={report.state!r}, "
            f"package_uuid={report.package_uuid!r}). Package it successfully first.",
        )

    # Refuse to start a second deploy while one is in flight for this run.
    if report.deploy_state == "running":
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"A deploy is already running for run {run_id!r}.",
        )
    # ...and while a configuration change is restarting the Deployment MCP.
    if _deploy_mcp_restarting:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "The deployment environments are being reconfigured; try again in a moment.")

    # Validate the target against what the Deployment MCP actually knows.
    try:
        known = require_environment_names(await hub.call(DEPLOY_MCP, "list_environments", {}))
    except McpUnexpectedResponseError as exc:
        # The server answered, but not with environments: say so, not "unknown target_env".
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, f"Deployment MCP returned an unusable environment list: {exc}"
        ) from exc
    except McpError as exc:
        raise HTTPException(http_status_for(exc), f"Deployment MCP unavailable: {exc}") from exc
    if not any(n.casefold() == body.target_env.casefold() for n in known):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"Unknown target_env {body.target_env!r}. Configured environments: {', '.join(known) or 'none'}.",
        )
    if body.target_env.casefold() == SOURCE_ENV.casefold():
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            f"target_env {body.target_env!r} is the source environment; choose a different target.",
        )

    report.deploy_requested_by = body.requested_by
    log.info("[%s] deploy requested -> %s by %s (sync=%s)", run_id, body.target_env, body.requested_by or "?", sync)

    if sync:
        try:
            try:
                await deployment.run(report, body.target_env, inspect_first=body.inspect_first,
                                     **({"accept_drift": body.accept_drift} if body.accept_drift else {}))
            finally:
                persist_run(report)
        except BaseException as exc:  # noqa: BLE001 - mapped onto a status code
            return JSONResponse(
                status_code=http_status_for(exc),
                content={
                    "action": "failed",
                    "error_code": error_code_for(exc),
                    "error": str(exc),
                    "details": getattr(exc, "details", None),
                    "run": report.model_dump(),
                },
            )
        return JSONResponse(status_code=status.HTTP_200_OK, content={"action": "completed", "run": report.model_dump()})

    # Detached: flip state to running now so an immediate re-POST is rejected.
    report.deploy_state = "running"
    report.deploy_target_env = body.target_env
    task = asyncio.create_task(
        _deploy_detached(report, body.target_env, body.inspect_first, body.accept_drift), name=f"deploy:{run_id}")
    _background.add(task)
    task.add_done_callback(_background.discard)

    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={
            "action": "accepted",
            "run_id": run_id,
            "target_env": body.target_env,
            "status_url": str(request.url_for("get_run", run_id=run_id)),
            "message": f"Deploy of run {run_id} to {body.target_env} started.",
        },
    )


@app.get("/runs/{run_id}", name="get_run")
async def get_run(run_id: str) -> RunReport:
    report = store.get(run_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run {run_id!r}")
    return report


@app.get("/runs")
async def list_runs(limit: int = Query(20, ge=1, le=200)) -> list[RunReport]:
    return store.list(limit)


async def _resume_detached(report: RunReport, body: ReviewRequest, plan: ReviewPlan) -> None:
    """Background entry point for a reviewed run: failures live on the run report."""
    try:
        await workflow.resume(report, body, plan)
    except BaseException:  # noqa: BLE001 - already recorded by workflow.resume
        log.warning("[%s] reviewed run finished with state=%s (%s)", report.run_id, report.state, report.error_code)


@app.post(
    "/runs/{run_id}/review",
    responses={
        200: {"description": "The run continued inline (sync) or was held"},
        202: {"description": "Review accepted; the run continues in the background"},
        404: {"description": "No such run"},
        409: {"description": "The run is not waiting for review"},
        422: {"description": "A decision cannot be applied; nothing changed"},
    },
)
async def review_run(
    run_id: str,
    body: ReviewRequest,
    request: Request,
    sync: bool = Query(False, description="Continue the run inline and return its terminal status code"),
):
    """A person's decisions on a `needs_review` run (PICKER_MODE=v2): include, exclude and conflict decisions."""
    report = store.get(run_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run {run_id!r}")
    if report.state != "needs_review" or report._resume is None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Run {run_id!r} is {report.state!r}; only a run waiting for review (needs_review) can be reviewed.")
    try:
        plan = workflow.plan_review(report, body)
    except ReviewRejectedError as exc:
        return JSONResponse(
            status_code=exc.http_status,
            content={"action": "rejected", "error_code": exc.code, "error": str(exc), "details": exc.details})
    if plan.hold:
        workflow.hold(report, body, plan)
        return JSONResponse(status_code=status.HTTP_200_OK, content={"action": "held", "run": report.model_dump()})
    if sync:
        try:
            await workflow.resume(report, body, plan)
        except BaseException as exc:  # noqa: BLE001 - mapped onto a status code
            return JSONResponse(
                status_code=http_status_for(exc),
                content={"action": "failed", "error_code": error_code_for(exc), "error": str(exc),
                         "details": getattr(exc, "details", None), "run": report.model_dump()})
        return JSONResponse(status_code=status.HTTP_200_OK, content={"action": "completed", "run": report.model_dump()})
    report.state = "running"                       # a second POST is now refused
    task = asyncio.create_task(_resume_detached(report, body, plan), name=f"review:{run_id}")
    _background.add(task)
    task.add_done_callback(_background.discard)
    return JSONResponse(
        status_code=status.HTTP_202_ACCEPTED,
        content={"action": "accepted", "run_id": run_id, "status_url": str(request.url_for("get_run", run_id=run_id)),
                 "message": f"Review of run {run_id} accepted; it continues in the background."})


# --------------------------------------------------------------------------- #
# The ledger: mark shipped, release a ticket, and a read-only view
# --------------------------------------------------------------------------- #
async def _resolve_app_param(app_ref: str) -> tuple[str, str | None]:
    """An application given by uuid or by exact (case-insensitive) name, found through the Dev MCP."""
    listing = require_dict(
        await workflow._dev("listApplications", {"query": app_ref, "limit": 50}), tool="listApplications", server=DEV_MCP)
    for row in PackagingWorkflow._rows(listing, "items"):
        if str(row.get("uuid")) == app_ref or str(row.get("name") or "").casefold() == app_ref.casefold():
            return str(row["uuid"]), row.get("name")
    raise HTTPException(status.HTTP_404_NOT_FOUND, f"No application {app_ref!r}")


class MarkShippedRequest(BaseModel):
    """Body for POST /ledger/mark-shipped: tell the ledger that objects already reached an environment."""

    model_config = ConfigDict(extra="forbid")

    app: str = Field(..., min_length=1)
    env: str = Field(..., min_length=1, max_length=120)
    objects: list[str] = Field(..., min_length=1, description="Object uuids or exact names")
    note: str | None = None
    marked_by: str | None = None


@app.post("/ledger/mark-shipped")
async def mark_shipped(body: MarkShippedRequest):
    """Record objects as shipped at their CURRENT non-draft version, read live (for a manual deploy)."""
    app_uuid, app_name = await _resolve_app_param(body.app)
    inventory, issues = await load_app_inventory(workflow._dev, app_uuid)
    if issues:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"The inventory of {body.app!r} could not be loaded completely: {issues}")
    resolved: dict[str, dict[str, Any]] = {}
    problems: list[str] = []
    for ref in body.objects:
        hits = [u for u in ([ref] if ref in inventory else [])] or [
            u for u, m in inventory.items() if (m.get("name") or "").casefold() == ref.casefold()]
        if len(hits) != 1:
            problems.append(f"{ref!r}: " + ("not in this application" if not hits else f"ambiguous ({len(hits)} objects share that name)"))
            continue
        resolved[hits[0]] = {"uuid": hits[0], "name": inventory[hits[0]].get("name"), "type": inventory[hits[0]].get("type")}
    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "; ".join(problems))
    reads = await read_tokens(EvidenceContext(workflow._dev), list(resolved.values()))
    unreadable = [f"{r.name or r.uuid}: {r.error}" for r in reads.values() if r.error]
    if unreadable:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not read the current version of: " + "; ".join(unreadable))
    rows = [{"object_uuid": u, "token": r.token, "saved_on": r.saved_on, "name": r.name, "type": r.type}
            for u, r in reads.items()]
    get_ledger(readonly=False).ship(
        app_uuid, body.env, rows, ticket_id=None, run_id=None, shipped_at=_utcnow(), evidence="manual",
        marked_by=body.marked_by, note=body.note)
    log.info("mark-shipped: %d object(s) of %s to %s by %s", len(rows), app_name or app_uuid, body.env, body.marked_by)
    return {"app_uuid": app_uuid, "env": body.env, "marked": [
        {"uuid": r["object_uuid"], "name": r["name"], "type": r["type"], "token": r["token"]} for r in rows]}


@app.post("/tickets/{ticket_id}/release")
async def release_ticket(
    ticket_id: str,
    app: str | None = Query(None, description="Limit to one application (uuid or name); default: every application"),
    released_by: str | None = Query(None, max_length=200, description="Who asked (the console sends the Appian user)"),
):
    """Release this ticket's UNSHIPPED claims, so other tickets can ship those versions. Shipped claims stay."""
    app_uuid = (await _resolve_app_param(app))[0] if app else None
    released = get_ledger(readonly=False).release_ticket(app_uuid, ticket_id)
    log.info("released %d claim(s) of %s by %s", len(released), ticket_id, released_by or "?")
    return {"ticket_id": ticket_id, "app_uuid": app_uuid, "released_by": released_by, "count": len(released), "released": [
        {"uuid": c.object_uuid, "name": c.name, "type": c.type, "token": c.token, "run_id": c.run_id} for c in released]}


@app.get("/ledger")
async def ledger_view(
    app: str = Query(..., min_length=1, description="Application uuid or name"),
    env: str = Query(..., min_length=1, description="The environment whose shipped state to read"),
):
    """What is pending, what is claimed and what has shipped. Read-only: it writes nothing, in Appian or the ledger."""
    token = _DRY_RUN.set(True)                        # only get*, list* and validate* tools can be called
    try:
        app_uuid, app_name = await _resolve_app_param(app)
        inventory, issues = await load_app_inventory(workflow._dev, app_uuid)
        ledger = get_ledger(readonly=True)
        pending = await discover_pending(
            EvidenceContext(workflow._dev), ledger, EVIDENCE_CONFIG, app_uuid=app_uuid, app_name=app_name,
            env=env, inventory=inventory)
    finally:
        _DRY_RUN.reset(token)
    shipped = ledger.shipped_for(app_uuid, env)
    return {
        "app": {"uuid": app_uuid, "name": app_name}, "env": env,
        "baseline": pending.baseline.isoformat() if pending.baseline else None,
        "inventory_issues": issues,
        "pending": [{"uuid": o.uuid, "name": o.name, "type": o.type, "versions": [v.token for v in o.pending],
                     "previous_version": o.previous_token} for o in pending.objects],
        "claimed": [{"uuid": c.object_uuid, "name": c.name, "type": c.type, "token": c.token, "ticket_id": c.ticket_id,
                     "run_id": c.run_id, "claimed_at": c.claimed_at.isoformat() if c.claimed_at else None,
                     "carries": c.carries} for c in ledger.all_claims(app_uuid)],
        "shipped": [{"uuid": u, "name": r.name or (inventory.get(u) or {}).get("name"), "type": r.type,
                     "token": r.version_token, "shipped_at": r.shipped_at.isoformat(), "ticket_id": r.ticket_id,
                     "evidence": r.evidence, "in_inventory": u in inventory} for u, r in shipped.items()],
    }


@app.get("/healthz")
async def healthz():
    mcp_status = hub.status()
    # Only the Dev MCP gates health: packaging is the core function. The
    # Deployment MCP is reported but never degrades health, since deploy is a
    # manual, optional action layered on top of packaging.
    required = [DEV_MCP]
    healthy = all(mcp_status.get(name, {}).get("connected") for name in required)
    deploy_status = mcp_status.get(DEPLOY_MCP, {"connected": False, "error": "not configured", "toolCount": 0})
    return JSONResponse(
        status_code=status.HTTP_200_OK if healthy else status.HTTP_503_SERVICE_UNAVAILABLE,
        content={
            "status": "ok" if healthy else "degraded",
            "triggerStatus": TRIGGER_STATUS,
            "defaultApplicationUuid": DEFAULT_APP_UUID or None,
            "authRequired": bool(WEBHOOK_TOKEN),
            "mcpServers": mcp_status,
            "deploymentServer": {
                "name": DEPLOY_MCP,
                "connected": bool(deploy_status.get("connected")),
                "error": deploy_status.get("error"),
            },
        },
    )


@app.get("/environments")
async def environments():
    """List the deployment environments the Deployment MCP is configured for.

    Powers the target-environment picker on the board. Returns an empty list
    (not an error) when the Deployment MCP is unavailable, so the UI can show a
    disabled control rather than break.
    """
    try:
        names = require_environment_names(await hub.call(DEPLOY_MCP, "list_environments", {}))
    except (McpError, WorkflowError) as exc:
        return {"environments": [], "available": False, "detail": str(exc)}
    # The source environment is never a valid deploy target (the deploy endpoint
    # rejects it), so don't offer it in the picker.
    names = [n for n in names if n.casefold() != SOURCE_ENV.casefold()]
    return {"environments": names, "available": True}


@app.get("/mcp/tools")
async def mcp_tools(server: str = Query(DEV_MCP)):
    """Handy during development: what does this MCP server actually expose?"""
    try:
        return {"server": server, "tools": hub.get(server).tools}
    except McpUnavailableError as exc:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, exc.message) from exc


@app.post("/mcp/connect")
async def mcp_connect():
    """Start (or retry) the MCP servers without restarting the API. A server that is connected is left alone."""
    results = await hub.start([DEV_MCP, DEPLOY_MCP])
    return {"results": {k: (v or "connected") for k, v in results.items()}, "status": hub.status()}


# --------------------------------------------------------------------------- #
# Release Console: configuration (user mapping, deployment environments)
# --------------------------------------------------------------------------- #
console_store = ConsoleConfigStore(CONSOLE_CONFIG_PATH)
CONSOLE_CONFIG: ConsoleConfig = ConsoleConfig()
_config_lock = asyncio.Lock()
_deploy_mcp_restarting = False
# The variables of the Deployment MCP env block (mcp.json) that the store replaces. Read once, at start-up,
# from the untouched mcp.json values, so an environment deleted in the console stays deleted after a restart.
_MCP_JSON_MANAGED_VARS: set[str] = set()


def _apply_users(cfg: ConsoleConfig) -> None:
    """New runs use this mapping at once: EvidenceConfig is replaced, never mutated (it is frozen)."""
    global EVIDENCE_CONFIG
    EVIDENCE_CONFIG = dc_replace(EVIDENCE_CONFIG, user_map=cfg.user_map(), jira_id_format=cfg.id_format)


def _deploy_env_overrides(cfg: ConsoleConfig, previous: ConsoleConfig | None = None) -> dict[str, str | None]:
    """What to change in the Deployment MCP env: drop every managed variable, then set the stored ones."""
    drop = set(_MCP_JSON_MANAGED_VARS)
    for old in (previous.environments if previous else {}):
        drop.update(env_var_names(old))
    overrides: dict[str, str | None] = {var: None for var in drop}
    overrides.update(cfg.deploy_env())
    return overrides


def _init_console_config() -> None:
    """Load (or, on first start, seed) the console config and apply it before the MCP servers start.

    A broken config file stops the start-up with a clear error rather than silently losing the mapping.
    """
    global CONSOLE_CONFIG, _MCP_JSON_MANAGED_VARS
    server = hub.config(DEPLOY_MCP)
    mcp_env = dict(server.env) if server else {}
    _MCP_JSON_MANAGED_VARS = managed_var_names(mcp_env)
    try:
        cfg, seeded = console_store.load_or_seed(os.environ, mcp_env)
    except ConfigError as exc:
        raise RuntimeError(f"Console config {CONSOLE_CONFIG_PATH} is invalid: {exc}") from None
    CONSOLE_CONFIG = cfg
    _apply_users(cfg)
    if server is not None:
        for var, value in _deploy_env_overrides(cfg).items():
            if value is None:
                server.env.pop(var, None)
            else:
                server.env[var] = value
    log.info("Console config %s: %d user mapping(s) (%s), environments: %s",
             "seeded" if seeded else "loaded", len(cfg.users), cfg.id_format, ", ".join(sorted(cfg.environments)) or "none")


def _running_deploys() -> list[str]:
    return [r.run_id for r in store.list(10_000) if r.deploy_state == "running"]


async def _deploy_env_names() -> list[str] | None:
    """The environments the Deployment MCP is serving now, or None when it is not connected."""
    try:
        return require_environment_names(await hub.call(DEPLOY_MCP, "list_environments", {}))
    except (McpError, WorkflowError):
        return None


async def _config_view() -> dict[str, Any]:
    names = await _deploy_env_names()
    deploy = hub.status().get(DEPLOY_MCP, {"connected": False, "error": "not configured"})
    return {**CONSOLE_CONFIG.redacted(source=SOURCE_ENV, default_target=TARGET_ENV, connected=names),
            "deployment_server": {"name": DEPLOY_MCP, "connected": bool(deploy.get("connected")),
                                  "error": deploy.get("error"), "environments": names or []}}


async def _save_and_restart(new: ConsoleConfig, what: str) -> dict[str, Any]:
    """Persist `new` and restart only the Deployment MCP with it. On a failed start the previous file and
    process are put back and 502 is returned. Caller holds `_config_lock`."""
    global CONSOLE_CONFIG, _deploy_mcp_restarting
    running = _running_deploys()
    if running:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"A deploy is running ({', '.join(running)}); change the environments when it has finished.")
    previous = CONSOLE_CONFIG
    console_store.save(new)
    _deploy_mcp_restarting = True
    try:
        error = await hub.restart(DEPLOY_MCP, _deploy_env_overrides(new, previous))
    finally:
        _deploy_mcp_restarting = False
    if error:
        console_store.save(previous)              # the file matches the process that is running again
        log.error("Console config: %s not applied; the Deployment MCP did not start with it: %s", what, error)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY,
                            f"{what} was not applied: the Deployment MCP did not start with it ({error}). "
                            "The previous environments are back in use.")
    CONSOLE_CONFIG = new
    log.info("Console config: %s; Deployment MCP restarted", what)
    return await _config_view()


class ConsoleUser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    jira_id: str = Field(..., min_length=1, max_length=255)
    appian_user: str = Field(..., min_length=1, max_length=255)


class UsersUpdate(BaseModel):
    """Body for PUT /config/users: the whole mapping (it replaces the stored one)."""

    model_config = ConfigDict(extra="forbid")

    id_format: str | None = Field(default=None, description="account_id, email or display_name; default: unchanged")
    users: list[ConsoleUser] = Field(default_factory=list)
    changed_by: str | None = Field(default=None, max_length=200)


class EnvironmentUpdate(BaseModel):
    """Body for PUT /config/environments/{name}. Omit `api_key` (or send it empty) to keep the stored key."""

    model_config = ConfigDict(extra="forbid")

    domain: str = Field(..., min_length=1, max_length=255)
    api_key: str | None = Field(default=None, max_length=4096, repr=False)
    api_version: str | None = Field(default=None, description="v1, v2 or v3; default: unchanged, or v2 when new")
    changed_by: str | None = Field(default=None, max_length=200)


@app.get("/config")
async def get_config():
    """Users, environments (never their keys: only `key_set`), the source and the default target."""
    return await _config_view()


@app.put("/config/users")
async def put_users(body: UsersUpdate):
    """Replace the Jira-to-Appian user mapping. New runs use it at once; no restart."""
    global CONSOLE_CONFIG
    async with _config_lock:
        try:
            fmt, users = ConsoleConfig.check_users(
                body.id_format or CONSOLE_CONFIG.id_format, ((u.jira_id, u.appian_user) for u in body.users))
        except ConfigError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
        new = ConsoleConfig(id_format=fmt, users=users, environments=CONSOLE_CONFIG.environments)
        console_store.save(new)
        CONSOLE_CONFIG = new
        _apply_users(new)
    log.info("Console config: user mapping replaced by %s (%d user(s), %s)", body.changed_by or "?", len(users), fmt)
    return await _config_view()


@app.put("/config/environments/{name}")
async def put_environment(name: str, body: EnvironmentUpdate):
    """Add or edit a deployment environment, then restart only the Deployment MCP with it."""
    try:
        env_name = check_env_name(name)
        domain = normalize_env_domain(body.domain)
    except ConfigError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
    async with _config_lock:
        current = CONSOLE_CONFIG.environments.get(env_name)
        key = (body.api_key or "").strip() or (current.api_key if current else "")
        if not key:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"a new environment ({env_name!r}) needs an api_key")
        try:
            version = check_api_version(body.api_version or (current.api_version if current else None))
        except ConfigError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, str(exc)) from None
        envs = dict(CONSOLE_CONFIG.environments)
        envs[env_name] = Environment(domain=domain, api_key=key, api_version=version)
        new = ConsoleConfig(id_format=CONSOLE_CONFIG.id_format, users=CONSOLE_CONFIG.users, environments=envs)
        what = (f"environment {env_name!r} {'updated' if current else 'added'} by {body.changed_by or '?'}"
                + (" (new API key)" if (body.api_key or "").strip() else ""))
        return await _save_and_restart(new, what)


@app.delete("/config/environments/{name}")
async def delete_environment(name: str, changed_by: str | None = Query(None, max_length=200)):
    """Remove a deployment environment (never the source or the default target), then restart the Deployment MCP."""
    env_name = name.strip().lower()
    if env_name.casefold() in {SOURCE_ENV.casefold(), TARGET_ENV.casefold()}:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"{env_name!r} is the {'source' if env_name.casefold() == SOURCE_ENV.casefold() else 'default target'}"
                            " environment and cannot be deleted")
    async with _config_lock:
        if env_name not in CONSOLE_CONFIG.environments:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No environment {env_name!r}")
        envs = {n: e for n, e in CONSOLE_CONFIG.environments.items() if n != env_name}
        new = ConsoleConfig(id_format=CONSOLE_CONFIG.id_format, users=CONSOLE_CONFIG.users, environments=envs)
        return await _save_and_restart(new, f"environment {env_name!r} deleted by {changed_by or '?'}")


@app.post("/config/apply")
async def apply_config():
    """Restart the Deployment MCP with the stored environments (e.g. after it failed) and return what it serves."""
    async with _config_lock:
        return await _save_and_restart(CONSOLE_CONFIG, "stored environments re-applied")


# --------------------------------------------------------------------------- #
# Release Console: slim reads and the remaining actions
# --------------------------------------------------------------------------- #
@app.get("/console/health")
async def console_health():
    """/healthz for the console: always 200 (Appian integrations treat 503 as a failed call), same facts."""
    mcp_status = hub.status()
    dev = mcp_status.get(DEV_MCP, {})
    deploy = mcp_status.get(DEPLOY_MCP, {})
    return {
        "status": "ok" if dev.get("connected") else "degraded",
        "dev_server": {"name": DEV_MCP, "connected": bool(dev.get("connected")), "error": dev.get("error"),
                       "tool_count": int(dev.get("toolCount") or 0)},
        "deployment_server": {"name": DEPLOY_MCP, "connected": bool(deploy.get("connected")), "error": deploy.get("error"),
                              "tool_count": int(deploy.get("toolCount") or 0)},
        "picker_mode": picker_mode(),
        "running_deploys": len(_running_deploys()),
        "public_mode": PUBLIC_MODE,
        "time": _now(),
    }


@app.get("/console/runs")
async def console_runs(
    limit: int = Query(50, ge=1, le=200),
    state: str | None = Query(None, max_length=40, description="Only runs in this state"),
):
    """The Runs page: one slim row per run, newest first."""
    picked = [r for r in store.list(200) if not state or r.state == state][:limit]
    # Read the attributes directly: a full model_dump of every run on each auto-refresh would be megabytes.
    rows = [slim_summary({f: getattr(r, f) for f in _SUMMARY_FIELDS}) for r in picked]
    return {"count": len(rows), "runs": rows}


_SUMMARY_FIELDS = (
    "run_id", "ticket_id", "state", "deploy_state", "application_name", "application_uuid", "package_name",
    "package_uuid", "target_env", "deploy_target_env", "proposal", "review", "selected", "dry_run", "started_at",
    "finished_at", "deploy_finished_at", "error", "error_code",
)


@app.get("/console/runs/{run_id}")
async def console_run(run_id: str):
    """The Run detail page: steps, objects by tier with reasons and flags, the package, deploy and drift (< 30 KB)."""
    report = store.get(run_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run {run_id!r}")
    return slim_detail(report.model_dump(mode="json"))


class AbandonRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reviewer: str = Field(..., min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=500)


@app.post("/runs/{run_id}/abandon")
async def abandon_run(run_id: str, body: AbandonRequest):
    """Give up on a run waiting for review: it ends `held`, with nothing created or claimed."""
    report = store.get(run_id)
    if report is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No run {run_id!r}")
    if report.state != "needs_review":
        raise HTTPException(status.HTTP_409_CONFLICT,
                            f"Run {run_id!r} is {report.state!r}; only a run waiting for review can be abandoned.")
    workflow.abandon(report, body.reviewer, body.note)
    return {"action": "abandoned", "run": slim_summary(report.model_dump(mode="json"))}


class BaselineRequest(BaseModel):
    """Body for POST /ledger/baseline: "everything saved before `baseline_at` is on `env`"."""

    model_config = ConfigDict(extra="forbid")

    app: str = Field(..., min_length=1)
    env: str = Field(..., min_length=1, max_length=120)
    baseline_at: str = Field(..., min_length=10, max_length=40, description="ISO time with a zone, e.g. 2026-12-01T18:58:00Z")
    set_by: str | None = Field(default=None, max_length=200)


@app.post("/ledger/baseline")
async def set_baseline(body: BaselineRequest):
    """Reset the baseline of one application and environment in the ledger (it wins over PICKER_BASELINE_ISO)."""
    try:
        when = datetime.fromisoformat(body.baseline_at.strip().replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"baseline_at {body.baseline_at!r} is not an ISO time") from None
    if when.tzinfo is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY,
                            "baseline_at needs a time zone (add Z for UTC or +05:30 for IST)")
    if when > datetime.now(timezone.utc):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "baseline_at is in the future")
    app_uuid, app_name = await _resolve_app_param(body.app)
    ledger = get_ledger(readonly=False)
    previous = ledger.get_baseline(app_uuid, body.env)
    ledger.set_baseline(app_uuid, body.env, when.astimezone(timezone.utc), set_by=body.set_by or "console")
    log.info("baseline of %s / %s set to %s by %s", app_name or app_uuid, body.env, when.isoformat(), body.set_by or "?")
    return {"app_uuid": app_uuid, "app_name": app_name, "env": body.env,
            "baseline_at": when.astimezone(timezone.utc).isoformat(),
            "previous": previous.isoformat() if previous else None, "set_by": body.set_by or "console"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "appian_webhook_server:app",
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "8000")),
        loop="asyncio",  # Windows needs the Proactor loop for MCP child processes
        reload=False,
    )
