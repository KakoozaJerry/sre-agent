"""The AWS test lab (lab/aws): its server wiring, its faults, its guard rails.

The lab runs the agent on one EC2 instance against a k3s cluster.
Nothing here touches AWS. These tests pin three things:

- the lab's server (``lab/aws/agent/lab_app.py``) builds from the
  shipped pieces, diagnose-only by default, with fixes only when
  turned on;
- each fault the lab injects gives the agent the signals the
  README says it does, and the agent reaches the outcome the
  README promises (diagnose, or say "I don't know");
- the setup keeps its guard rails: loopback-only services, a
  read-only Kubernetes identity, no inbound network rule, IMDSv2,
  standard CPU credits and a budget alarm.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

from sre_agent.adapters import (
    AdapterSources,
    InMemoryKubernetesBackend,
    KubernetesReader,
    PodStatus,
)
from sre_agent.models import Incident, IncidentStatus, Target
from sre_agent.reasoning import DiagnosisReport, ReasoningLoop
from sre_agent.tools import (
    InMemoryLogsBackend,
    InMemoryMetricsBackend,
    LogEntry,
    MetricSample,
    PrometheusServiceStatusBackend,
    ToolLayer,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
LAB = REPO_ROOT / "lab" / "aws"
TARGET = Target(environment="lab", namespace="shop", service="checkout")
# The labels the sample service puts on its counters.
SERIES_LABELS = {"service": "checkout", "namespace": "shop", "environment": "demo"}


def _load_lab_app() -> ModuleType:
    path = LAB / "agent" / "lab_app.py"
    spec = importlib.util.spec_from_file_location("lab_app", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["lab_app"] = module
    spec.loader.exec_module(module)
    return module


def _read(relative: str) -> str:
    return (LAB / relative).read_text(encoding="utf-8")


# --- the lab's server ----------------------------------------------------


def test_lab_server_is_diagnose_only_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SRE_AGENT_LAB_ALLOW_FIXES", raising=False)
    lab_app = _load_lab_app()
    assert lab_app.fixes_allowed() is False
    client = TestClient(lab_app.create_lab_app())
    assert client.get("/health").status_code == 200
    # No approvals are held, so the approval routes refuse.
    assert client.get("/incidents/nope/approvals").status_code in {404, 409}
    reply = client.post(
        "/webhooks/generic",
        json={
            "alert_name": "CheckoutSlow",
            "service": "checkout",
            "namespace": "shop",
            "environment": "lab",
            "severity": "warning",
            "summary": "test",
        },
    )
    assert reply.status_code < 300
    rows = client.get("/incidents").json()
    assert rows, "the alert should have opened an incident"
    incident_id = rows[0]["id"]
    refused = client.post(
        f"/incidents/{incident_id}/actions", json={"runbook_id": "restart-workload"}
    )
    assert refused.status_code == 409


@pytest.mark.parametrize("value", ["1", "true", "YES"])
def test_lab_server_turns_fixes_on_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("SRE_AGENT_LAB_ALLOW_FIXES", value)
    lab_app = _load_lab_app()
    assert lab_app.fixes_allowed() is True
    client = TestClient(lab_app.create_lab_app())
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize("value", ["0", "", "no", "maybe"])
def test_anything_else_keeps_fixes_off(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("SRE_AGENT_LAB_ALLOW_FIXES", value)
    assert _load_lab_app().fixes_allowed() is False


def test_lab_policy_needs_a_human_and_stays_in_shop() -> None:
    policy = _load_lab_app().lab_policy("lab")
    assert policy.environment == "lab"
    assert policy.granted_tier.name == "ACT_WITH_APPROVAL"
    assert policy.allowed_namespaces == {"shop"}
    assert policy.max_replicas_affected == 3


def test_lab_server_refuses_plain_http_to_another_machine(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SRE_AGENT_LAB_ALLOW_FIXES", raising=False)
    monkeypatch.setenv("SRE_AGENT_LAB_PROMETHEUS_URL", "http://10.0.0.5:9090")
    with pytest.raises(ValueError):
        _load_lab_app().create_lab_app()


# --- the faults ----------------------------------------------------------


def _diagnose(
    *,
    errors: float | None,
    requests: float | None,
    error_logs: int,
    pods: list[tuple[str, int, int]],
) -> tuple[Incident, DiagnosisReport]:
    """Diagnose one fault picture with the lab's source types, in memory."""
    now = datetime.now(UTC)
    metrics = InMemoryMetricsBackend()
    if errors is not None:
        metrics.add_series(
            "http_request_errors_total", SERIES_LABELS, [MetricSample(timestamp=now, value=errors)]
        )
    if requests is not None:
        metrics.add_series(
            "http_requests_total", SERIES_LABELS, [MetricSample(timestamp=now, value=requests)]
        )
    logs = InMemoryLogsBackend(
        [
            LogEntry(
                timestamp=now,
                service="checkout",
                namespace="shop",
                level="ERROR",
                message="downstream call timed out",
            )
            for _ in range(error_logs)
        ]
    )
    tools = ToolLayer(metrics=metrics, logs=logs, services=PrometheusServiceStatusBackend(metrics))
    kube = KubernetesReader(
        InMemoryKubernetesBackend(
            [
                PodStatus(
                    name=f"checkout-{i}",
                    namespace="shop",
                    phase=phase,
                    ready_containers=ready,
                    total_containers=1,
                    restarts=restarts,
                    service="checkout",
                )
                for i, (phase, ready, restarts) in enumerate(pods)
            ]
        )
    )
    incident = Incident(title="lab fault", target=TARGET)
    incident.transition(IncidentStatus.TRIAGING)
    report = ReasoningLoop(tools, adapters=AdapterSources(kubernetes=kube)).diagnose(incident)
    return incident, report


def _top(report: DiagnosisReport) -> str:
    return max(report.hypotheses, key=lambda h: h.confidence).statement


def test_dependency_timeout_is_diagnosed_from_logs_and_metric() -> None:
    incident, report = _diagnose(errors=7, requests=40, error_logs=7, pods=[("Running", 0, 0)])
    assert incident.status is IncidentStatus.DIAGNOSED
    assert "timing out" in _top(report)


@pytest.mark.parametrize("restarts", [4, 5])
def test_crash_looping_rollout_is_diagnosed_as_a_not_ready_pod(restarts: int) -> None:
    # bad-config and memory-limit look the same to the agent: the old
    # pod serves, the new one restarts. It cannot name the cause.
    incident, report = _diagnose(
        errors=0, requests=60, error_logs=0, pods=[("Running", 1, 0), ("Running", 0, restarts)]
    )
    assert incident.status is IncidentStatus.DIAGNOSED
    top = _top(report)
    assert "not fully ready" in top
    assert "memory" not in top.lower() and "config" not in top.lower()


def test_liveness_restarts_alone_are_escalated() -> None:
    incident, report = _diagnose(errors=None, requests=None, error_logs=0, pods=[("Running", 1, 6)])
    assert incident.status is IncidentStatus.ESCALATED
    assert report.summary.startswith("I don't know")


def test_cpu_pressure_is_escalated_because_no_cpu_signal_reaches_the_agent() -> None:
    incident, report = _diagnose(errors=0, requests=200, error_logs=0, pods=[("Running", 1, 0)])
    assert incident.status is IncidentStatus.ESCALATED
    assert report.summary.startswith("I don't know")


def test_every_fault_the_readme_lists_is_one_lab_sh_injects() -> None:
    script = _read("scripts/lab.sh")
    readme = _read("README.md")
    for fault in ("dependency-timeout", "bad-config", "memory-limit", "liveness", "cpu"):
        assert f"      {fault})" in script
        assert f"`{fault}`" in readme


# --- guard rails ---------------------------------------------------------


def test_services_listen_on_loopback_only() -> None:
    monitoring = _read("k8s/monitoring.yaml")
    assert "--web.listen-address=127.0.0.1:9090" in monitoring
    assert "--web.listen-address=127.0.0.1:9093" in monitoring
    assert "--host 127.0.0.1 --port 8080" in _read("systemd/sre-agent.service")
    assert "--address=127.0.0.1" in _read("systemd/sre-lab-kube-proxy.service")
    assert "--address 127.0.0.1" in _read("systemd/sre-lab-logs-forward.service")


def test_agent_identity_reads_only_until_fixes_are_turned_on() -> None:
    rbac = _read("k8s/agent-rbac.yaml")
    verbs = set(re.findall(r"verbs:\s*\[([^\]]*)\]", rbac))
    found = {v.strip().strip('"') for group in verbs for v in group.split(",")}
    assert found <= {"get", "list", "watch"}, found
    fix = _read("k8s/agent-fix-binding.yaml")
    assert fix.count('resourceNames: ["checkout"]') == 2
    assert "delete" not in fix
    # Setup never binds the write role; only `lab.sh enable-fixes` does.
    bootstrap = _read("scripts/bootstrap.sh")
    applied = [line for line in bootstrap.splitlines() if "kubectl apply" in line]
    assert applied and not any("agent-fix-binding" in line for line in applied)
    assert "SRE_AGENT_LAB_ALLOW_FIXES=0" in bootstrap


def test_terraform_keeps_the_instance_closed_and_cheap() -> None:
    main = _read("terraform/main.tf")
    assert "ingress" not in main
    assert 'http_tokens   = "required"' in main
    assert 'cpu_credits = "standard"' in main
    assert "encrypted             = true" in main
    assert 'resource "aws_budgets_budget"' in main
    assert "AmazonSSMManagedInstanceCore" in main
    # Bedrock rights are invoke-only and off unless asked for.
    assert "count  = var.enable_bedrock ? 1 : 0" in main
    bedrock = main.split('data "aws_iam_policy_document" "bedrock_invoke"')[1].split("\n}\n")[0]
    assert set(re.findall(r'"(bedrock:[A-Za-z]+)"', bedrock)) == {
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream",
    }
    variables = _read("terraform/variables.tf")
    assert re.search(r'variable "enable_bedrock" \{[^}]*default\s+= false', variables)
    assert re.search(r'variable "auto_stop_hours" \{[^}]*default\s+= 4', variables)


def test_terraform_state_and_variables_stay_out_of_git() -> None:
    ignored = _read("terraform/.gitignore").split()
    for pattern in ("*.tfstate", "terraform.tfvars", ".terraform/"):
        assert pattern in ignored


def test_ci_checks_the_lab_terraform_and_manifests() -> None:
    ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "hashicorp/setup-terraform@" in ci
    assert "terraform fmt -check -recursive" in ci
    assert "terraform validate" in ci
    assert "kubectl apply -f lab/aws/k8s/monitoring.yaml" in ci
    assert "rollout status deployment/prometheus" in ci
