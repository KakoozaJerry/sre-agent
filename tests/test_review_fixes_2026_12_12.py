"""Regression tests for fixes from the 2026-12-12 code review."""

from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient

from sre_agent.audit import AuditLog
from sre_agent.ingestion import IncidentStore
from sre_agent.policy import EnvironmentPolicy, Tier
from sre_agent.runbooks import RunbookExecutor, demo_runbooks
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
    "fingerprint": "review-2026-12-12",
}


def _setup() -> TestClient:
    _, backend = demo_runbooks()
    return TestClient(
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
            audit_log=AuditLog(),
        )
    )


# --- A1: two different approved fixes cannot both run on one incident ---


def test_concurrent_approvals_of_two_fixes_run_only_one(
    monkeypatch: pytest.MonkeyPatch,
):
    """Approving a restart and a scale at once must not run both.

    Each pending action passes its own "still diagnosed?" check, but
    the first run moves the incident to mitigating. Without one lock
    held from that check through the run, the second approval saw
    the incident still diagnosed and ran a second fix alongside the
    first.
    """
    runs: list[str] = []
    original = RunbookExecutor.execute

    def slow_execute(self, action, decision):  # type: ignore[no-untyped-def]
        runs.append(action.runbook_id)
        time.sleep(0.2)  # widen the check-then-run window
        return original(self, action, decision)

    monkeypatch.setattr(RunbookExecutor, "execute", slow_execute)
    client = _setup()
    incident_id = client.post("/webhooks/generic", json=ALERT).json()["incident_id"]
    restart = client.post(
        f"/incidents/{incident_id}/actions",
        json={"runbook_id": "restart-workload"},
    ).json()["pending"]
    scale = client.post(
        f"/incidents/{incident_id}/actions",
        json={"runbook_id": "scale-replicas", "parameters": {"replicas": 3}},
    ).json()["pending"]
    assert restart["id"] != scale["id"]

    barrier = threading.Barrier(2)
    codes: list[int] = []

    def approve(pending_id: str) -> None:
        barrier.wait()
        response = client.post(
            f"/incidents/{incident_id}/approvals/{pending_id}/approve",
            headers=APPROVER_HEADERS,
        )
        codes.append(response.status_code)

    threads = [
        threading.Thread(target=approve, args=(p["id"],)) for p in (restart, scale)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sorted(codes) == [200, 409]
    assert len(runs) == 1
    found = client.get(f"/incidents/{incident_id}").json()
    assert found["status"] == "mitigating"
    # The approval that lost the race was never decided, so it is not
    # marked approved and nothing was spent on it.
    states = {
        row["id"]: row["status"]
        for row in client.get(f"/incidents/{incident_id}/approvals").json()
    }
    assert sorted(states.values()) == ["approved", "pending"]
