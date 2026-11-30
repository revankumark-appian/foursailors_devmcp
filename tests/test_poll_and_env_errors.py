"""Deployment polling and list_environments must treat unreadable answers as errors.

* A `poll_deployment_status` or `poll_inspection_status` answer that is not a JSON
  object with a recognised status is never a success. It raises a
  PollResponseError (a DeploymentError) and the run ends `needs_attention`: the
  answer proves neither that the step worked nor that it failed.
* `list_environments` answering plain text, or an empty list, raises a clear MCP
  error instead of the misleading "unknown target_env".
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import appian_webhook_server as a
from appian_mcp_client import McpUnexpectedResponseError
from test_deploy import StubHub, _clean, _errors, _report

TEXT = "Internal server error"


def poll(result):
    return {"completed": True, "timed_out": False, "result": result}


async def run_deploy(hub, **kw):
    report = _report()
    with pytest.raises(a.PollResponseError) as err:
        await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=kw.pop("inspect_first", True))
    return report, err.value


# --------------------------------------------------------------------------- #
# Export and deploy polls
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("answer", [
    TEXT,                                                    # plain text
    "",                                                      # empty text
    None,                                                    # nothing at all
    ["COMPLETED"],                                           # a list
    {"completed": True, "timed_out": False},                 # no result and no status
    poll({}),                                                # empty record
    poll({"uuid": "x"}),                                     # no status
    poll({"status": ""}),                                    # blank status
    poll({"status": "SOMETHING_NEW"}),                       # unknown status
    poll({"status": "IN_PROGRESS"}),                         # not terminal, yet "completed"
    poll("COMPLETED"),                                       # status as bare text
    poll({"error": True, "message": "APNX-1-4552-004"}),     # explicit error object
    {"completed": False, "timed_out": False, "result": {"status": "COMPLETED"}},   # returned without completing
])
async def test_an_unreadable_export_poll_is_never_a_success(answer):
    hub = StubHub(inspect_seq=[_clean()], overrides={"poll_deployment_status": answer})
    report, err = await run_deploy(hub)
    assert report.deploy_state == "needs_attention"
    assert report.deploy_error_code == "deployment_poll_unreadable" and report.deploy_error
    assert isinstance(err, a.DeploymentError) and a.http_status_for(err) == 502
    # The export was not trusted, so nothing was downloaded, inspected or deployed.
    assert not {"download_exported_package", "inspect_package", "deploy_package"} & set(hub.calls)
    assert report.deploy_steps[-1].status == "failed"


async def test_a_plain_text_answer_names_the_text_in_the_error():
    hub = StubHub(inspect_seq=[_clean()], overrides={"poll_deployment_status": TEXT})
    report, err = await run_deploy(hub)
    assert "returned text instead of a status object" in str(err) and TEXT in str(err)
    assert err.details == {"response": TEXT}


async def test_an_unreadable_deploy_poll_does_not_report_success_or_clean_failure():
    # The export poll is fine; the deploy poll is not. The deploy may have run.
    answers = iter([poll({"status": "COMPLETED", "uuid": "exp"}), TEXT])
    hub = StubHub(inspect_seq=[_clean()], overrides={"poll_deployment_status": lambda *_: next(answers)})

    class Hub(StubHub):
        async def call(self, server, tool, arguments=None, **kw):
            if tool == "poll_deployment_status":
                self.calls.append(tool)
                return next(answers)
            return await super().call(server, tool, arguments, **kw)

    hub = Hub(inspect_seq=[_clean()])
    report, err = await run_deploy(hub)
    assert "deploy_package" in hub.calls                      # it was sent...
    assert report.deploy_state == "needs_attention"           # ...but is not claimed as done or failed
    assert report.deploy_uuid == "dep-uuid" and report.deploy_log is None


async def test_a_recognised_status_still_works():
    hub = StubHub(inspect_seq=[_clean()])
    report = _report()
    await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=True)
    assert report.deploy_state == "succeeded"


@pytest.mark.parametrize("status_text", sorted(a.DEPLOYMENT_POLL_STATUSES))
def test_every_recognised_deployment_status_is_accepted(status_text):
    record = a.recognised_poll_record(poll({"status": status_text.lower()}), tool="t", subject="s",
                                      statuses=a.DEPLOYMENT_POLL_STATUSES)
    assert record["status"] == status_text.lower()


async def test_a_timeout_is_still_a_clean_failure_not_needs_attention():
    hub = StubHub(inspect_seq=[_clean()], overrides={"poll_deployment_status": {
        "completed": False, "timed_out": True, "result": {"status": "IN_PROGRESS"}}})
    report = _report()
    with pytest.raises(a.DeploymentError) as err:
        await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=True)
    assert not isinstance(err.value, a.PollResponseError)
    assert report.deploy_state == "failed"


# --------------------------------------------------------------------------- #
# Inspection polls
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("answer", [
    TEXT,
    None,
    {"completed": True, "timed_out": False},
    poll({}),
    poll({"summary": {"problems": {"totalErrors": 0}}}),     # looks clean, but no status
    poll({"status": "WEIRD"}),
    poll({"status": "IN_PROGRESS"}),
    poll(TEXT),
])
async def test_an_unreadable_inspection_poll_is_never_a_clean_inspection(answer):
    hub = StubHub(inspect_seq=[answer])
    # StubHub wraps inspection results in a poll; pass the raw answer through a subclass.

    class Hub(StubHub):
        async def call(self, server, tool, arguments=None, **kw):
            if tool == "poll_inspection_status":
                self.calls.append(tool)
                return answer
            return await super().call(server, tool, arguments, **kw)

    hub = Hub(inspect_seq=[_clean()])
    report, err = await run_deploy(hub)
    assert report.deploy_state == "needs_attention" and report.deploy_error_code == "deployment_poll_unreadable"
    assert "deploy_package" not in hub.calls
    assert hub.calls.count("export_package") == 1             # no auto-fix pass was attempted


async def test_an_explicit_inspection_error_object_is_still_the_readable_api_error_path():
    hub = StubHub(inspect_seq=[{"error": True, "message": "APNX-1-4552-005"}])
    report = _report()
    await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=True)     # controlled stop, no raise
    assert report.deploy_state == "needs_attention" and "deploy_package" not in hub.calls
    assert report.deploy_error is None


async def test_an_inspection_failed_status_is_recognised():
    hub = StubHub(inspect_seq=[{"status": "FAILED", "summary": {"problems": {"totalErrors": 0, "totalWarnings": 0}}}])
    report = _report()
    await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=True)
    assert report.deploy_state == "needs_attention" and "deploy_package" not in hub.calls


async def test_inspection_errors_still_autofix_with_a_recognised_poll():
    hub = StubHub(inspect_seq=[_errors("u-1"), _clean()],
                  inventory={"u-1": {"name": "Customer", "type": "RECORD_TYPE"}})
    report = _report()
    await a.DeploymentWorkflow(hub).run(report, "target", inspect_first=True)
    assert report.deploy_state == "succeeded"


# --------------------------------------------------------------------------- #
# Over HTTP
# --------------------------------------------------------------------------- #
def _store_run():
    r = a.RunReport(run_id="run-poll", ticket_id="APP-1", jira_status="ready for test", target_env="target",
                    state="succeeded", package_uuid="pkg-1", application_uuid="app-1")
    a.store._runs[r.run_id] = r
    if r.run_id not in a.store._order:
        a.store._order.append(r.run_id)
    return r


def test_the_deploy_endpoint_reports_an_unreadable_poll_as_a_502_with_needs_attention(monkeypatch):
    hub = StubHub(inspect_seq=[_clean()], overrides={
        "poll_deployment_status": TEXT, "list_environments": {"environments": ["source", "target"]}})
    monkeypatch.setattr(a.hub, "call", hub.call)
    report = _store_run()
    resp = TestClient(a.app).post("/runs/run-poll/deploy?sync=true", json={"target_env": "target"})
    assert resp.status_code == 502
    body = resp.json()
    assert body["error_code"] == "deployment_poll_unreadable" and TEXT in body["error"]
    assert body["run"]["deploy_state"] == "needs_attention" == report.deploy_state


# --------------------------------------------------------------------------- #
# list_environments
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("answer, expect", [
    (TEXT, "returned text instead of an environment list"),
    ("", "returned text instead of an environment list"),
    (None, "returned NoneType instead of an environment list"),
    (7, "returned int instead of an environment list"),
    ({"environments": []}, "returned no environments"),
    ([], "returned no environments"),
    ({}, "returned no environments"),
    ({"unexpected": ["source"]}, "returned no environments"),
])
def test_require_environment_names_rejects_unusable_answers(answer, expect):
    with pytest.raises(McpUnexpectedResponseError) as err:
        a.require_environment_names(answer)
    assert expect in str(err.value) and err.value.tool == "list_environments"
    assert "unknown target_env" not in str(err.value).lower()


def test_require_environment_names_accepts_real_answers():
    assert a.require_environment_names({"environments": ["source", "target"]}) == ["source", "target"]
    assert a.require_environment_names(["source"]) == ["source"]


@pytest.fixture
def env_client(monkeypatch):
    answer = {"value": {"environments": ["source", "target"]}}

    async def fake(server, tool, arguments=None, **kw):
        assert tool == "list_environments"
        return answer["value"]

    monkeypatch.setattr(a.hub, "call", fake)
    return TestClient(a.app), answer


@pytest.mark.parametrize("answer", [TEXT, "", {"environments": []}])
def test_deploy_endpoint_gives_a_clear_error_not_unknown_target_env(env_client, answer):
    client, holder = env_client
    holder["value"] = answer
    _store_run()
    resp = client.post("/runs/run-poll/deploy", json={"target_env": "target"})
    assert resp.status_code == 502
    detail = resp.json()["detail"]
    assert "unusable environment list" in detail and "Unknown target_env" not in detail


def test_deploy_endpoint_still_rejects_a_really_unknown_target(env_client):
    client, _ = env_client
    _store_run()
    resp = client.post("/runs/run-poll/deploy", json={"target_env": "bogus"})
    assert resp.status_code == 422 and "Unknown target_env" in resp.json()["detail"]


@pytest.mark.parametrize("answer", [TEXT, {"environments": []}])
def test_environments_endpoint_reports_unavailable_with_the_reason(env_client, answer):
    client, holder = env_client
    holder["value"] = answer
    body = client.get("/environments").json()
    assert body["available"] is False and body["environments"] == []
    assert "returned" in body["detail"]


async def test_packaging_check_target_env_skips_with_a_clear_reason():
    from picking_support import make_payload, make_report, pt_hub

    hub = pt_hub(list_environments=TEXT)
    report = make_report()
    await a.PackagingWorkflow(hub)._step_check_target_env(make_payload(["x"]), report)
    step = report.steps[-1]
    assert step.status == "skipped" and "unusable environment list" in step.detail and TEXT in step.detail
