"""Regression tests for fixes from the 2026-12-10 code review."""

from __future__ import annotations

from fastapi.testclient import TestClient

from sre_agent.audit import AuditLog
from sre_agent.ingestion import IncidentStore
from sre_agent.models import Target
from sre_agent.policy import EnvironmentPolicy, Tier
from sre_agent.runbooks import demo_runbooks
from sre_agent.server import APPROVER_TOKEN_HEADER, create_app
from sre_agent.tools import demo_tool_layer

APPROVER_HEADERS = {APPROVER_TOKEN_HEADER: "approver-token"}
ALERT = {
    "alert_name": "HighErrorRate",
    "service": "checkout",
    "namespace": "shop",
    "environment": "demo",
    "severity": "critical",
    "summary": "Checkout errors are above 10%",
    "fingerprint": "abc123",
}


def _setup():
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
        f"/incidents/{incident_id}/actions", json={"runbook_id": "restart-workload"}
    ).json()["pending"]
    return client, backend, audit, incident_id, pending


# --- S1: a pending action cannot run once its incident is resolved ---


def test_a_pending_action_for_a_resolved_incident_does_not_run():
    client, backend, _, incident_id, pending = _setup()
    resolved = client.post("/webhooks/generic", json={**ALERT, "status": "resolved"})
    assert resolved.json()["status"] == "resolved"
    response = client.post(
        f"/incidents/{incident_id}/approvals/{pending['id']}/approve",
        headers=APPROVER_HEADERS,
    )
    assert response.status_code == 409
    assert "resolved" in response.json()["detail"]
    state = backend.get(Target(environment="demo", namespace="shop", service="checkout"))
    assert state is not None and state.restarts == 0


# --- S2: a rejection is written to the audit log with the rejecter ---


def test_a_rejection_is_audited_with_the_rejecters_name():
    client, _, audit, incident_id, pending = _setup()
    response = client.post(
        f"/incidents/{incident_id}/approvals/{pending['id']}/reject",
        headers=APPROVER_HEADERS,
    )
    assert response.status_code == 200
    last = audit.for_incident(incident_id)[-1]
    assert last.decision == "deny"
    assert "rejected by Abraham" in last.reason
    assert last.parameters_hash == pending["parameters_hash"]
