"""Regression tests for fixes from the 2026-12-02 code review."""

from __future__ import annotations

import threading
import time

from fastapi.testclient import TestClient

from sre_agent.audit import AuditLog
from sre_agent.ingestion import IncidentStore
from sre_agent.models import Incident, IncidentStatus, Target
from sre_agent.policy import EnvironmentPolicy, Tier
from sre_agent.reasoning import ReasoningLoop
from sre_agent.runbooks import demo_runbooks
from sre_agent.server import APPROVER_TOKEN_HEADER, create_app
from sre_agent.tools import demo_tool_layer

ALERT = {
    "alert_name": "HighErrorRate",
    "service": "checkout",
    "namespace": "shop",
    "environment": "demo",
    "severity": "critical",
    "summary": "Checkout errors are above 10%",
    "fingerprint": "pod-a",
}


# --- R1: two alerts grouping into one incident diagnose it once ---


class _SlowStatus:
    """The demo tool layer, with a slow first evidence step."""

    def __init__(self) -> None:
        self._inner = demo_tool_layer()
        self.status_calls = 0

    def get_service_status(self, target):  # type: ignore[no-untyped-def]
        self.status_calls += 1
        time.sleep(0.2)  # widen the triage window
        return self._inner.get_service_status(target)

    def search_logs(self, request):  # type: ignore[no-untyped-def]
        return self._inner.search_logs(request)

    def query_metrics(self, request):  # type: ignore[no-untyped-def]
        return self._inner.query_metrics(request)


def test_grouped_alerts_racing_in_diagnose_the_incident_once():
    tools = _SlowStatus()
    store = IncidentStore()
    client = TestClient(create_app(store, tool_layer=tools))  # type: ignore[arg-type]
    codes: list[int] = []

    def send(fingerprint: str) -> None:
        response = client.post(
            "/webhooks/generic", json={**ALERT, "fingerprint": fingerprint}
        )
        codes.append(response.status_code)

    first = threading.Thread(target=send, args=("pod-a",))
    first.start()
    time.sleep(0.05)  # the first alert is now mid-diagnosis
    second = threading.Thread(target=send, args=("pod-b",))
    second.start()
    first.join()
    second.join()

    assert codes == [200, 200]
    assert tools.status_calls == 1
    (incident,) = store.list_incidents()
    assert incident.status is IncidentStatus.DIAGNOSED


# --- R2: an action cannot be approved once its incident resolved ---


def test_an_approval_is_refused_after_the_incident_resolved():
    _, backend = demo_runbooks()
    audit = AuditLog()
    client = TestClient(
        create_app(
            IncidentStore(),
            approver_tokens={"approver-token": "Abraham"},
            tool_layer=demo_tool_layer(),
            approval_policy=EnvironmentPolicy(
                environment="demo",
                granted_tier=Tier.ACT_WITH_APPROVAL,
                max_replicas_affected=5,
            ),
            runbook_backend=backend,
            audit_log=audit,
        )
    )
    incident_id = client.post("/webhooks/generic", json=ALERT).json()["incident_id"]
    pending = client.post(
        f"/incidents/{incident_id}/actions",
        json={"runbook_id": "restart-workload"},
    ).json()["pending"]
    resolved = client.post(
        "/webhooks/generic", json={**ALERT, "status": "resolved"}
    )
    assert resolved.status_code == 200
    assert client.get(f"/incidents/{incident_id}").json()["status"] == "resolved"

    response = client.post(
        f"/incidents/{incident_id}/approvals/{pending['id']}/approve",
        headers={APPROVER_TOKEN_HEADER: "approver-token"},
    )
    assert response.status_code == 409
    assert "resolved" in response.json()["detail"]
    state = backend.get(
        Target(environment="demo", namespace="shop", service="checkout")
    )
    assert state is not None and state.restarts == 0
    # Nothing beyond the proposal reached the audit log.
    assert [r.decision for r in audit.for_incident(incident_id)] == [
        "require_approval"
    ]


# --- R3: an unfinished plan does not ask the backend ---


class _CountingBackend:
    name = "counting"

    def __init__(self) -> None:
        self.calls = 0

    def reason(self, context):  # type: ignore[no-untyped-def]
        self.calls += 1
        return [], []


def test_a_failed_core_plan_does_not_call_the_backend():
    class Down:
        def get_service_status(self, target):  # type: ignore[no-untyped-def]
            raise TimeoutError("status endpoint timed out")

    backend = _CountingBackend()
    incident = Incident(
        title="HighErrorRate on checkout",
        target=Target(environment="demo", namespace="shop", service="checkout"),
    )
    loop = ReasoningLoop(Down(), backend=backend)  # type: ignore[arg-type]
    loop.diagnose(incident)
    assert incident.status is IncidentStatus.ESCALATED
    assert backend.calls == 0


def test_a_spent_budget_does_not_call_the_backend():
    backend = _CountingBackend()
    incident = Incident(
        title="HighErrorRate on checkout",
        target=Target(environment="demo", namespace="shop", service="checkout"),
    )
    loop = ReasoningLoop(demo_tool_layer(), max_steps=1, backend=backend)  # type: ignore[arg-type]
    report = loop.diagnose(incident)
    assert incident.status is IncidentStatus.ESCALATED
    assert "step budget" in report.summary
    assert backend.calls == 0


# --- Design calls settled at merge: escalated, duplicate pendings ---


def _approval_client():
    _, backend = demo_runbooks()
    store = IncidentStore()
    client = TestClient(
        create_app(
            store,
            approver_tokens={"approver-token": "Abraham"},
            tool_layer=demo_tool_layer(),
            approval_policy=EnvironmentPolicy(
                environment="demo",
                granted_tier=Tier.ACT_WITH_APPROVAL,
                max_replicas_affected=5,
            ),
            runbook_backend=backend,
            audit_log=AuditLog(),
        )
    )
    incident_id = client.post("/webhooks/generic", json=ALERT).json()["incident_id"]
    return client, store, backend, incident_id


def test_an_approval_is_refused_once_the_incident_escalated():
    client, store, backend, incident_id = _approval_client()
    pending = client.post(
        f"/incidents/{incident_id}/actions",
        json={"runbook_id": "restart-workload"},
    ).json()["pending"]
    (incident,) = store.list_incidents()
    incident.transition(IncidentStatus.ESCALATED)
    response = client.post(
        f"/incidents/{incident_id}/approvals/{pending['id']}/approve",
        headers={APPROVER_TOKEN_HEADER: "approver-token"},
    )
    assert response.status_code == 409
    assert "escalated" in response.json()["detail"]
    state = backend.get(
        Target(environment="demo", namespace="shop", service="checkout")
    )
    assert state is not None and state.restarts == 0


def test_proposing_the_same_fix_twice_returns_the_same_pending():
    client, _, _, incident_id = _approval_client()
    first = client.post(
        f"/incidents/{incident_id}/actions",
        json={"runbook_id": "restart-workload"},
    ).json()["pending"]
    second = client.post(
        f"/incidents/{incident_id}/actions",
        json={"runbook_id": "restart-workload"},
    ).json()["pending"]
    assert second["id"] == first["id"]
    held = client.get(f"/incidents/{incident_id}/approvals").json()
    assert [p["id"] for p in held] == [first["id"]]
