"""ROADMAP M4.3 and M4.4: the Kubernetes code against a real cluster.

These tests run only in the kind-cluster CI job, which creates a
throwaway cluster, applies ``demo/kind/checkout.yaml`` and starts
``kubectl proxy`` on 127.0.0.1:8001, then sets
``SRE_AGENT_KIND_API`` to that address. Everywhere else the
variable is unset and the tests are skipped, so a laptop run never
touches a cluster.

What they prove: the read adapter lists the real pods of the
checkout deployment, and the Tier 2 runbook backend scales and
restarts it for real, through the runbook executor, with the
change visible in the cluster afterwards.
"""

from __future__ import annotations

import os
import time

import pytest

from sre_agent.adapters.kubernetes import KubernetesApiBackend
from sre_agent.kubernetes_runbooks import (
    RESTARTED_AT_ANNOTATION,
    KubernetesWorkloadBackend,
)
from sre_agent.models import Target
from sre_agent.policy import Decision, PolicyResult
from sre_agent.runbooks import RunbookExecutor, build_action

API = os.environ.get("SRE_AGENT_KIND_API", "").strip()
pytestmark = pytest.mark.skipif(
    not API, reason="SRE_AGENT_KIND_API is not set (only the kind CI job sets it)"
)

TARGET = Target(environment="kind", namespace="shop", service="checkout")
APPROVED = PolicyResult(decision=Decision.ALLOW, reason="approved in the test")


def _wait_for(check: object, seconds: float = 120.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if check():  # type: ignore[operator]
            return
        time.sleep(2)
    raise AssertionError("the cluster did not reach the expected state in time")


def _running_pods() -> int:
    pods = KubernetesApiBackend(API).fetch("shop", "checkout")
    return sum(1 for pod in pods if pod.phase == "Running")


def test_read_adapter_lists_the_real_pods() -> None:
    _wait_for(lambda: _running_pods() >= 1)
    pods = KubernetesApiBackend(API).fetch("shop", "checkout")
    assert pods
    assert all(pod.name.startswith("checkout-") for pod in pods)


def test_runbook_backend_scales_the_real_deployment() -> None:
    backend = KubernetesWorkloadBackend(API, "kind")
    executor = RunbookExecutor(backend)
    state = backend.get(TARGET)
    assert state is not None
    wanted = 2 if state.replicas != 2 else 1
    action = build_action(
        "scale-replicas", TARGET, {"replicas": wanted}, backend, rationale="kind test"
    )
    executor.execute(action, APPROVED)
    after = backend.get(TARGET)
    assert after is not None and after.replicas == wanted
    _wait_for(lambda: _running_pods() == wanted)


def test_runbook_backend_restarts_the_real_deployment() -> None:
    backend = KubernetesWorkloadBackend(API, "kind")
    executor = RunbookExecutor(backend)
    before = backend.get(TARGET)
    assert before is not None
    old_pods = {pod.name for pod in KubernetesApiBackend(API).fetch("shop", "checkout")}
    action = build_action("restart-workload", TARGET, {}, backend, rationale="kind test")
    executor.execute(action, APPROVED)
    after = backend.get(TARGET)
    assert after is not None and after.restarts == before.restarts + 1
    raw = backend._request(backend._path(TARGET))  # read the stamp back
    assert isinstance(raw, dict)
    assert RESTARTED_AT_ANNOTATION in raw["spec"]["template"]["metadata"]["annotations"]

    def replaced() -> bool:
        pods = KubernetesApiBackend(API).fetch("shop", "checkout")
        running = {pod.name for pod in pods if pod.phase == "Running"}
        return bool(running) and running.isdisjoint(old_pods)

    _wait_for(replaced)
