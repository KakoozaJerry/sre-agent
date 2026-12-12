"""The AWS test lab's server: the shipped server, wired to the lab.

In plain words, this is the agent the AWS lab runs on its one
EC2 instance. It is ``sre_agent.server.create_app`` with the lab's
own live sources plugged in, and nothing else changed:

- **Metrics and service status** come from the lab's Prometheus
  (``PrometheusMetricsBackend`` and
  ``PrometheusServiceStatusBackend``), which scrapes the checkout
  pods in the lab's k3s cluster.
- **Log lines** come from the checkout service itself
  (``SampleServiceLogsBackend``), through a ``kubectl
  port-forward`` the lab keeps open on this machine.
- **Pods** come from the Kubernetes read adapter
  (``KubernetesApiBackend``), through ``kubectl proxy`` on this
  machine, signed in as the lab's read-only ``sre-agent`` service
  account.
- **Fixes are off by default.** With ``SRE_AGENT_LAB_ALLOW_FIXES``
  unset, the server diagnoses only: it holds no approvals and the
  approval routes answer 409. Set it to ``1`` (and bind the lab's
  ``sre-agent-fix`` role, see ``lab/aws/scripts/lab.sh``) and
  approved fixes run through the Tier 2 Kubernetes runbook backend
  (``KubernetesWorkloadBackend``): restart and scale only, each one
  approved by a named human, rollback refused.

Every address is plain http to this machine (127.0.0.1), the one
plain-http case the backend address rules always accept, so no
exception to those rules is needed. Addresses can be changed with
environment variables, and are still checked by the same rules:

- ``SRE_AGENT_LAB_PROMETHEUS_URL`` (default ``http://127.0.0.1:9090``)
- ``SRE_AGENT_LAB_LOGS_URL`` (default ``http://127.0.0.1:18000``)
- ``SRE_AGENT_LAB_KUBE_API`` (default ``http://127.0.0.1:8001``)
- ``SRE_AGENT_LAB_ENVIRONMENT`` (default ``lab``): the environment
  name the alerts carry and the policy grants.

Run it the way the lab's systemd unit does:

    uvicorn --app-dir lab/aws/agent --factory lab_app:create_lab_app \
        --host 127.0.0.1 --port 8080

This file is lab glue, not part of the installed package: it only
composes pieces that ship in ``sre_agent``.
"""

from __future__ import annotations

import os

from fastapi import FastAPI

from sre_agent.adapters import AdapterSources, KubernetesApiBackend, KubernetesReader
from sre_agent.kubernetes_runbooks import KubernetesWorkloadBackend
from sre_agent.policy import EnvironmentPolicy, Tier
from sre_agent.server import create_app
from sre_agent.tools import (
    PrometheusMetricsBackend,
    PrometheusServiceStatusBackend,
    SampleServiceLogsBackend,
    ToolLayer,
)

ENV_PROMETHEUS_URL = "SRE_AGENT_LAB_PROMETHEUS_URL"
ENV_LOGS_URL = "SRE_AGENT_LAB_LOGS_URL"
ENV_KUBE_API = "SRE_AGENT_LAB_KUBE_API"
ENV_ENVIRONMENT = "SRE_AGENT_LAB_ENVIRONMENT"
ENV_ALLOW_FIXES = "SRE_AGENT_LAB_ALLOW_FIXES"

DEFAULT_PROMETHEUS_URL = "http://127.0.0.1:9090"
DEFAULT_LOGS_URL = "http://127.0.0.1:18000"
DEFAULT_KUBE_API = "http://127.0.0.1:8001"
DEFAULT_ENVIRONMENT = "lab"
LAB_NAMESPACE = "shop"
# The lab runs one checkout copy and scales to three at most.
MAX_REPLICAS_AFFECTED = 3


def _env(name: str, default: str) -> str:
    return (os.environ.get(name) or "").strip() or default


def fixes_allowed() -> bool:
    """True only when the operator turned fixes on, on purpose."""
    return _env(ENV_ALLOW_FIXES, "0").lower() in {"1", "true", "yes"}


def lab_tool_layer(prometheus_url: str, logs_url: str) -> ToolLayer:
    """The lab's core sources: Prometheus, and checkout's own log lines."""
    metrics = PrometheusMetricsBackend(prometheus_url)
    logs = SampleServiceLogsBackend(logs_url)
    services = PrometheusServiceStatusBackend(metrics)
    return ToolLayer(metrics=metrics, logs=logs, services=services)


def lab_adapters(kube_api: str) -> AdapterSources:
    """The one extra source in the lab: the Kubernetes pod listing."""
    return AdapterSources(kubernetes=KubernetesReader(KubernetesApiBackend(kube_api)))


def lab_policy(environment: str) -> EnvironmentPolicy:
    """Tier 2 in the lab environment, shop namespace only.

    Every fix needs a named human's approval. Nothing is
    pre-approved: the Kubernetes backend refuses to start with a
    policy that pre-approves anything.
    """
    return EnvironmentPolicy(
        environment=environment,
        granted_tier=Tier.ACT_WITH_APPROVAL,
        max_replicas_affected=MAX_REPLICAS_AFFECTED,
        allowed_namespaces={LAB_NAMESPACE},
    )


def create_lab_app() -> FastAPI:
    """Build the lab's server from the environment (a uvicorn factory)."""
    prometheus_url = _env(ENV_PROMETHEUS_URL, DEFAULT_PROMETHEUS_URL)
    logs_url = _env(ENV_LOGS_URL, DEFAULT_LOGS_URL)
    kube_api = _env(ENV_KUBE_API, DEFAULT_KUBE_API)
    environment = _env(ENV_ENVIRONMENT, DEFAULT_ENVIRONMENT)
    tool_layer = lab_tool_layer(prometheus_url, logs_url)
    adapters = lab_adapters(kube_api)
    if not fixes_allowed():
        # Diagnose only: no policy and no runbook backend, so the
        # server holds no approvals and nothing can change the cluster.
        return create_app(tool_layer=tool_layer, adapters=adapters)
    return create_app(
        tool_layer=tool_layer,
        adapters=adapters,
        approval_policy=lab_policy(environment),
        runbook_backend=KubernetesWorkloadBackend(kube_api, environment),
    )
