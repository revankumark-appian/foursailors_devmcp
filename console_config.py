"""Release Console configuration store: the Jira-to-Appian user mapping and the deployment environments.

The orchestrator owns this configuration; the Appian Release Console edits it through the /config routes.
It lives in `state/console_config.json` (git-ignored, like the ledger):

    {
      "version": 1,
      "id_format": "display_name",
      "users": {"Jeevan": "jeevan"},
      "environments": {"target": {"domain": "site.appian-sites.net", "api_key": "...", "api_version": "v3"}}
    }

API keys are WRITE-ONLY. They are stored here (the Deployment MCP needs them as environment variables) but no
function in this module returns them except `ConsoleConfig.deploy_env`, whose result goes only to the
Deployment MCP child process. `redacted()` is the only view meant for API responses.

On first start the file is seeded from what the orchestrator used before, so nothing is lost:
`JIRA_TO_APPIAN_USERS` / `JIRA_USER_ID_FORMAT` from the environment (.env) and the `APPIAN_<ENV>_DOMAIN`,
`_API_KEY`, `_API_VERSION` variables of the Deployment MCP entry in mcp.json.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

from picker_evidence import JIRA_ID_FORMATS, normalize_jira_id

log = logging.getLogger("appian.console_config")

CONFIG_VERSION = 1
# The Deployment MCP turns APPIAN_<ENV>_DOMAIN into the environment name <env> (lowercased), and reads
# APPIAN_DOMAIN as the environment "default". Names here follow the same rule so they round-trip.
ENV_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
_ENV_DOMAIN_VAR_RE = re.compile(r"^APPIAN_([A-Z][A-Z0-9_]*)_DOMAIN$")
_HOST_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::\d{1,5})?$")
API_VERSIONS = ("v1", "v2", "v3")
DEFAULT_API_VERSION = "v2"                       # the Deployment MCP's own default
MAX_ID_LENGTH = 255


class ConfigError(ValueError):
    """A configuration value is invalid. The message never contains an API key."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def normalize_domain(domain: str) -> str:
    """Reduce a pasted domain (full URL, trailing slash, /suite path) to the bare host, then check it.

    Same reduction as the Deployment MCP's `normalize_domain`, plus a host-name check so a typo fails here
    rather than as a network error at deploy time.
    """
    value = str(domain or "").strip()
    if "//" in value:
        value = value.split("//", 1)[1]
    value = value.strip("/").split("/", 1)[0]
    if not value or not _HOST_RE.match(value) or ".." in value:
        raise ConfigError(f"domain {domain!r} is not a host name (expected e.g. 'mysite.appian-sites.net')")
    return value.lower()


def env_prefix(name: str) -> str:
    """The variable prefix the Deployment MCP reads for an environment: APPIAN for 'default', else APPIAN_<NAME>."""
    return "APPIAN" if name == "default" else f"APPIAN_{name.upper()}"


def env_var_names(name: str) -> tuple[str, str, str]:
    p = env_prefix(name)
    return f"{p}_DOMAIN", f"{p}_API_KEY", f"{p}_API_VERSION"


def check_env_name(name: str) -> str:
    value = str(name or "").strip().lower()
    if not ENV_NAME_RE.match(value):
        raise ConfigError(
            f"environment name {name!r} must start with a letter and use only a-z, 0-9 and _ (max 40)")
    return value


def check_api_version(version: str | None) -> str:
    value = str(version or DEFAULT_API_VERSION).strip().lower()
    if value not in API_VERSIONS:
        raise ConfigError(f"api_version must be one of {', '.join(API_VERSIONS)}, got {version!r}")
    return value


# --------------------------------------------------------------------------- #
# The configuration
# --------------------------------------------------------------------------- #
@dataclass
class Environment:
    domain: str
    api_key: str = field(repr=False)              # never in repr, so never in a logged object
    api_version: str = DEFAULT_API_VERSION


@dataclass
class ConsoleConfig:
    id_format: str = "account_id"
    users: dict[str, str] = field(default_factory=dict)          # raw Jira id (as typed) -> Appian username
    environments: dict[str, Environment] = field(default_factory=dict)

    # -- validation --------------------------------------------------------- #
    @staticmethod
    def check_users(id_format: str, users: Iterable[tuple[str, str]]) -> tuple[str, dict[str, str]]:
        """Validate a mapping. Returns (id_format, {jira_id: appian_user}). Raises ConfigError."""
        fmt = str(id_format or "").strip().lower()
        if fmt not in JIRA_ID_FORMATS:
            raise ConfigError(f"id_format must be one of {', '.join(JIRA_ID_FORMATS)}, got {id_format!r}")
        out: dict[str, str] = {}
        seen: dict[str, str] = {}
        for jira_id, appian_user in users:
            jira = str(jira_id or "").strip()
            user = str(appian_user or "").strip()
            if not jira or not user:
                raise ConfigError("every mapping row needs both a Jira id and an Appian username")
            if len(jira) > MAX_ID_LENGTH or len(user) > MAX_ID_LENGTH:
                raise ConfigError(f"ids are limited to {MAX_ID_LENGTH} characters")
            key = normalize_jira_id(jira, fmt)
            if key in seen:
                raise ConfigError(f"Jira ids {seen[key]!r} and {jira!r} are the same user under id_format {fmt!r}")
            seen[key] = jira
            out[jira] = user                       # Appian usernames are exact-case: kept as typed
        return fmt, out

    def user_map(self) -> dict[str, str]:
        """The mapping keyed the way EvidenceConfig compares (normalized Jira ids)."""
        return {normalize_jira_id(j, self.id_format): u for j, u in self.users.items()}

    # -- the Deployment MCP ------------------------------------------------- #
    def deploy_env(self) -> dict[str, str]:
        """APPIAN_<NAME>_DOMAIN / _API_KEY / _API_VERSION for every environment. Contains the keys:
        pass it only to the Deployment MCP child process, never to a response or a log."""
        env: dict[str, str] = {}
        for name, e in sorted(self.environments.items()):
            d, k, v = env_var_names(name)
            env[d], env[k], env[v] = e.domain, e.api_key, e.api_version
        return env

    # -- views -------------------------------------------------------------- #
    def redacted(self, *, source: str, default_target: str, connected: Iterable[str] | None = None) -> dict[str, Any]:
        """The view for API responses and the console: no API key, only whether one is set."""
        live = None if connected is None else {c.casefold() for c in connected}
        return {
            "id_format": self.id_format,
            "users": [{"jira_id": j, "appian_user": u} for j, u in sorted(self.users.items(), key=lambda x: x[0].casefold())],
            "environments": [
                {"name": n, "domain": e.domain, "api_version": e.api_version, "key_set": bool(e.api_key),
                 "is_source": n.casefold() == source.casefold(),
                 "is_default_target": n.casefold() == default_target.casefold(),
                 "connected": None if live is None else n.casefold() in live}
                for n, e in sorted(self.environments.items())],
            "source": source,
            "default_target": default_target,
        }

    # -- (de)serialisation -------------------------------------------------- #
    def to_json(self) -> dict[str, Any]:
        return {
            "version": CONFIG_VERSION,
            "id_format": self.id_format,
            "users": dict(self.users),
            "environments": {n: {"domain": e.domain, "api_key": e.api_key, "api_version": e.api_version}
                             for n, e in sorted(self.environments.items())},
        }

    @classmethod
    def from_json(cls, raw: Mapping[str, Any]) -> "ConsoleConfig":
        if not isinstance(raw, Mapping):
            raise ConfigError("the console config must be a JSON object")
        users_raw = raw.get("users") or {}
        if not isinstance(users_raw, Mapping):
            raise ConfigError("'users' must be an object of Jira id -> Appian username")
        fmt, users = cls.check_users(raw.get("id_format") or "account_id", users_raw.items())
        envs: dict[str, Environment] = {}
        envs_raw = raw.get("environments") or {}
        if not isinstance(envs_raw, Mapping):
            raise ConfigError("'environments' must be an object")
        for name, e in envs_raw.items():
            if not isinstance(e, Mapping):
                raise ConfigError(f"environment {name!r} must be an object")
            key = str(e.get("api_key") or "")
            if not key:
                raise ConfigError(f"environment {name!r} has no api_key")
            envs[check_env_name(name)] = Environment(
                domain=normalize_domain(e.get("domain", "")), api_key=key, api_version=check_api_version(e.get("api_version")))
        return cls(id_format=fmt, users=users, environments=envs)


# --------------------------------------------------------------------------- #
# Seeding from the old settings
# --------------------------------------------------------------------------- #
def environments_from_env(env: Mapping[str, str]) -> tuple[dict[str, Environment], list[str]]:
    """Read the Deployment MCP's environments out of its env block (mcp.json).

    Returns (environments with an API key, names skipped). An environment configured with an OAuth token or
    the keychain has no key to import; it is skipped and keeps working from mcp.json, but the console cannot
    edit it.
    """
    found: dict[str, Environment] = {}
    skipped: list[str] = []
    names = ["default"] if env.get("APPIAN_DOMAIN") else []
    names += [m.group(1).lower() for var in env if (m := _ENV_DOMAIN_VAR_RE.match(var))]
    for name in dict.fromkeys(names):
        d, k, v = env_var_names(name)
        key = (env.get(k) or "").strip()
        if not key:
            skipped.append(name)
            continue
        try:
            found[check_env_name(name)] = Environment(
                domain=normalize_domain(env.get(d, "")), api_key=key, api_version=check_api_version(env.get(v)))
        except ConfigError as exc:
            log.warning("Not importing deployment environment %r: %s", name, exc)
            skipped.append(name)
    return found, skipped


def managed_var_names(env: Mapping[str, str]) -> set[str]:
    """The variables in a Deployment MCP env block that this store replaces: the DOMAIN, API_KEY and
    API_VERSION of every API-key environment in it. Everything else in the block is passed through."""
    imported, _ = environments_from_env(env)
    return {var for name in imported for var in env_var_names(name)}


def seed_config(env: Mapping[str, str], deploy_env: Mapping[str, str]) -> tuple[ConsoleConfig, list[str]]:
    """A first configuration from the old settings. Returns (config, notes for the log - no secrets)."""
    notes: list[str] = []
    fmt = (env.get("JIRA_USER_ID_FORMAT") or "account_id").strip().lower()
    users: dict[str, str] = {}
    raw_map = (env.get("JIRA_TO_APPIAN_USERS") or "").strip()
    if raw_map:
        try:
            parsed = json.loads(raw_map)
            if isinstance(parsed, dict):
                users = {str(k): str(v) for k, v in parsed.items()}
        except json.JSONDecodeError:
            notes.append("JIRA_TO_APPIAN_USERS is not valid JSON; no users imported")
    fmt, users = ConsoleConfig.check_users(fmt, users.items())
    envs, skipped = environments_from_env(deploy_env)
    notes.append(f"imported {len(users)} user mapping(s) and environment(s) {', '.join(sorted(envs)) or 'none'}")
    if skipped:
        notes.append(f"not imported (no API key; still read from mcp.json): {', '.join(skipped)}")
    return ConsoleConfig(id_format=fmt, users=users, environments=envs), notes


# --------------------------------------------------------------------------- #
# The file
# --------------------------------------------------------------------------- #
class ConsoleConfigStore:
    """Loads and atomically saves `state/console_config.json`."""

    def __init__(self, path: Path | str):
        self.path = Path(path)

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self) -> ConsoleConfig:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{self.path} is not valid JSON (line {exc.lineno})") from None
        return ConsoleConfig.from_json(raw)

    def save(self, cfg: ConsoleConfig) -> None:
        """Write to a temp file in the same folder, then replace: a crash never leaves half a file."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".console_config.", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(cfg.to_json(), fh, indent=2, sort_keys=False)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def load_or_seed(self, env: Mapping[str, str], deploy_env: Mapping[str, str]) -> tuple[ConsoleConfig, bool]:
        """The stored config, or (first start) one seeded from the old settings and saved. Returns (cfg, seeded)."""
        if self.exists():
            return self.load(), False
        cfg, notes = seed_config(env, deploy_env)
        self.save(cfg)
        for note in notes:
            log.info("Console config seeded: %s", note)
        return cfg, True
