"""Tests for the ROADMAP.md M3 items (the agent observes itself)."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sre_agent.audit import AuditLog
from sre_agent.ingestion import IncidentStore
from sre_agent.metrics import AgentMetrics
from sre_agent.policy import EnvironmentPolicy, Tier
from sre_agent.reasoning import ReasoningLoop
from sre_agent.runbooks import demo_runbooks
from sre_agent.server import APPROVER_TOKEN_HEADER, TOKEN_HEADER, create_app
from sre_agent.tools import demo_tool_layer

APPROVER_HEADERS = {APPROVER_TOKEN_HEADER: "approver-token"}
TIER2 = EnvironmentPolicy(
    environment="demo", granted_tier=Tier.ACT_WITH_APPROVAL, max_replicas_affected=5
)


def _alert(**overrides: str) -> dict[str, str]:
    alert = {
        "alert_name": "HighErrorRate",
        "service": "checkout",
        "namespace": "shop",
        "environment": "demo",
        "severity": "critical",
        "summary": "Checkout errors are above 10%",
        "fingerprint": "m3-tests-1",
    }
    alert.update(overrides)
    return alert


def _client(**kwargs: object) -> TestClient:
    _, backend = demo_runbooks()
    options: dict[str, object] = {
        "approver_tokens": {"approver-token": "Abraham"},
        "tool_layer": demo_tool_layer(),
        "approval_policy": TIER2,
        "runbook_backend": backend,
        "audit_log": AuditLog(),
    }
    options.update(kwargs)
    return TestClient(create_app(IncidentStore(), **options))  # type: ignore[arg-type]


def _sample(text: str, series: str) -> float:
    for line in text.splitlines():
        if line.startswith(series + " "):
            return float(line.rsplit(" ", 1)[1])
    raise AssertionError(f"{series} not in the metrics output")


# --- M3.1 and M3.2: /metrics ------------------------------------------------


def test_metrics_count_alerts_diagnoses_decisions_and_approvals():
    client = _client()
    incident_id = client.post("/webhooks/generic", json=_alert()).json()["incident_id"]
    client.post("/webhooks/generic", json=_alert())  # a duplicate
    pending = client.post(
        f"/incidents/{incident_id}/actions", json={"runbook_id": "restart-workload"}
    ).json()["pending"]
    client.post(
        f"/incidents/{incident_id}/approvals/{pending['id']}/approve",
        headers=APPROVER_HEADERS,
    )
    # A second approval of the same pending action is refused.
    client.post(
        f"/incidents/{incident_id}/approvals/{pending['id']}/approve",
        headers=APPROVER_HEADERS,
    )
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    text = response.text
    assert _sample(text, 'sre_agent_alerts_total{result="created"}') == 1
    assert _sample(text, 'sre_agent_alerts_total{result="duplicate"}') == 1
    assert _sample(text, 'sre_agent_diagnoses_total{outcome="diagnosed"}') == 1
    assert _sample(text, 'sre_agent_incidents{state="mitigating"}') == 1
    assert _sample(text, 'sre_agent_policy_decisions_total{decision="require_approval"}') == 1
    assert _sample(text, 'sre_agent_policy_decisions_total{decision="allow"}') == 1
    assert _sample(text, 'sre_agent_approvals_total{outcome="approved"}') == 1
    assert _sample(text, 'sre_agent_approvals_total{outcome="refused"}') == 1
    # The histogram has its +Inf bucket equal to its count.
    inf = _sample(text, 'sre_agent_time_to_diagnosis_seconds_bucket{outcome="diagnosed",le="+Inf"}')
    assert inf == _sample(text, 'sre_agent_time_to_diagnosis_seconds_count{outcome="diagnosed"}') == 1
    assert _sample(text, 'sre_agent_time_to_diagnosis_seconds_bucket{outcome="diagnosed",le="120"}') == 1


def test_metrics_carry_no_alert_text():
    client = _client()
    client.post("/webhooks/generic", json=_alert(summary="SECRET-LOOKING TITLE", service="zz-svc"))
    text = client.get("/metrics").text
    assert "SECRET-LOOKING" not in text and "zz-svc" not in text


def test_metrics_are_behind_the_api_token():
    client = _client(auth_token="api-token")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={TOKEN_HEADER: "api-token"}).status_code == 200


def test_histogram_buckets_are_cumulative():
    metrics = AgentMetrics()
    metrics.diagnosis("diagnosed", 3.0)
    metrics.diagnosis("diagnosed", 200.0)
    text = metrics.render([], {})
    assert _sample(text, 'sre_agent_time_to_diagnosis_seconds_bucket{outcome="diagnosed",le="1"}') == 0
    assert _sample(text, 'sre_agent_time_to_diagnosis_seconds_bucket{outcome="diagnosed",le="5"}') == 1
    assert _sample(text, 'sre_agent_time_to_diagnosis_seconds_bucket{outcome="diagnosed",le="300"}') == 2
    assert _sample(text, 'sre_agent_time_to_diagnosis_seconds_sum{outcome="diagnosed"}') == 203
    with pytest.raises(ValueError):
        metrics.diagnosis("made-up", 1.0)


# --- M3.3: diagnosis off the request -----------------------------------------


def test_background_diagnosis_answers_before_the_diagnosis_finishes(
    monkeypatch: pytest.MonkeyPatch,
):
    release = threading.Event()
    original = ReasoningLoop.diagnose

    def slow(self, incident):  # type: ignore[no-untyped-def]
        release.wait(timeout=5)
        return original(self, incident)

    monkeypatch.setattr(ReasoningLoop, "diagnose", slow)
    client = _client(background_diagnosis=True)
    started = time.monotonic()
    answer = client.post("/webhooks/generic", json=_alert()).json()
    assert time.monotonic() - started < 2
    assert answer["status"] == "triaging" and answer["diagnosis"] is None
    release.set()
    client.app.state.diagnosis_queue.join()  # type: ignore[attr-defined]
    record = client.get(f"/incidents/{answer['incident_id']}").json()
    assert record["status"] == "diagnosed"
    assert client.get("/ready").json()["diagnosis"] == "background"


def test_background_diagnosis_can_be_turned_on_by_environment(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("SRE_AGENT_BACKGROUND_DIAGNOSIS", "1")
    assert _client().get("/ready").json()["diagnosis"] == "background"
    monkeypatch.setenv("SRE_AGENT_BACKGROUND_DIAGNOSIS", "0")
    assert _client().get("/ready").json()["diagnosis"] == "in request"


def test_diagnosis_stays_in_the_request_by_default():
    answer = _client().post("/webhooks/generic", json=_alert()).json()
    assert answer["status"] == "diagnosed"


# --- M3.4: /ready and the audit chain at start-up -----------------------------


def test_ready_needs_no_token_and_shows_no_incident_data():
    client = _client(auth_token="api-token")
    response = client.get("/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ready" and body["audit_chain"] == "not_checked"
    assert "incident" not in str(body).lower()


def test_an_intact_audit_file_is_reported_intact(tmp_path: Path):
    path = tmp_path / "audit.jsonl"
    client = _client(audit_log=AuditLog(path))
    incident_id = client.post("/webhooks/generic", json=_alert()).json()["incident_id"]
    client.post(f"/incidents/{incident_id}/actions", json={"runbook_id": "restart-workload"})
    restarted = _client(audit_log=AuditLog(path))
    assert restarted.get("/ready").json()["audit_chain"] == "intact"


def test_a_broken_audit_chain_is_logged_and_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    path = tmp_path / "audit.jsonl"
    client = _client(audit_log=AuditLog(path))
    incident_id = client.post("/webhooks/generic", json=_alert()).json()["incident_id"]
    client.post(f"/incidents/{incident_id}/actions", json={"runbook_id": "restart-workload"})
    path.write_text(path.read_text().replace("require_approval", "allow"))
    with caplog.at_level(logging.ERROR):
        restarted = _client(audit_log=AuditLog(path))
    assert restarted.get("/ready").json()["audit_chain"] == "broken"
    assert any("hash chain BROKEN" in r.getMessage() for r in caplog.records)


# --- M3.5: the Compose Prometheus scrapes the agent --------------------------

DEMO = Path(__file__).resolve().parents[1] / "demo" / "prometheus"


def test_compose_prometheus_scrapes_the_agent_and_loads_its_panel():
    config = (DEMO / "prometheus.yml").read_text(encoding="utf-8")
    assert "job_name: sre-agent" in config
    assert 'targets: ["sre-agent:8080"]' in config
    assert "- agent.yml" in config
    rules = (DEMO / "agent.yml").read_text(encoding="utf-8")
    for series in (
        "sre_agent:time_to_diagnosis_seconds:p50_1h",
        "sre_agent:escalation_ratio_1h",
        "sre_agent:open_incidents",
        "sre_agent:policy_decisions_per_minute",
    ):
        assert f"record: {series}" in rules
    # Every metric the panel reads is one the agent exposes.
    exposed = AgentMetrics().render([], {})
    for metric in (
        "sre_agent_time_to_diagnosis_seconds_bucket",
        "sre_agent_escalations_total",
        "sre_agent_diagnoses_total",
        "sre_agent_incidents",
        "sre_agent_policy_decisions_total",
    ):
        assert metric in rules and metric in exposed
    assert "alert:" not in rules
