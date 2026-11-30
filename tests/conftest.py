"""Make the repo-root modules (appian_webhook_server, appian_mcp_client,
mock_jira_app) importable from the tests directory."""

import os
import sys

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


@pytest.fixture(autouse=True)
def _isolated_picker_ledger(monkeypatch, tmp_path_factory):
    """No test may touch the real `state/picker.db`: every test gets its own ledger path.

    A test that cares about the ledger overrides PICKER_DB_PATH itself (and resets `_ledgers`).
    """
    import appian_webhook_server as a

    monkeypatch.setattr(a, "PICKER_DB_PATH", str(tmp_path_factory.mktemp("ledger") / "picker.db"))
    monkeypatch.setattr(a, "_ledgers", {})
    monkeypatch.setattr(a, "_app_locks", {})
