"""Roadmap M4: proof beyond seeded data.

M4.4: a Kubernetes runbook backend (restart and scale, Tier 2
only), tested here against a small fake API server on this
machine; the kind-cluster job runs the same backend against a
real cluster (tests/test_kind_cluster.py).

M4.2: a scoring run writes partial results as it goes, so a run
that dies part-way (the 16 November Gemini run left nothing)
leaves evidence on disk.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

import pytest

from sre_agent.backend_scores import PartialResults, score_backend
from sre_agent.evaluation import default_scenarios, run_evaluation
from sre_agent.kubernetes_runbooks import (
    RESTARTED_AT_ANNOTATION,
    RESTARTS_ANNOTATION,
    KubernetesWorkloadBackend,
    parse_deployment,
)
from sre_agent.models import Target
from sre_agent.policy import (
    Decision,
    EnvironmentPolicy,
    PolicyResult,
    Tier,
)
from sre_agent.regression import load_baseline
from sre_agent.runbooks import RunbookError, RunbookExecutor, build_action

REPO_ROOT = Path(__file__).resolve().parents[1]
BASELINE = load_baseline(REPO_ROOT / "evaluation" / "baseline.json")


def _lines(path: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_run_evaluation_reports_each_result_as_it_is_scored() -> None:
    seen: list[str] = []
    report = run_evaluation(on_result=lambda r: seen.append(r.scenario_id))
    assert seen == [r.scenario_id for r in report.results]
    assert len(seen) == report.total


def test_partial_results_appends_flushed_json_lines(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "partial.jsonl"
    partial = PartialResults(path, "demo")
    partial.write("started")
    partial.write("scenario", scenario_id="x", diagnosis_correct=True)
    lines = _lines(path)
    assert [line["step"] for line in lines] == ["started", "scenario"]
    assert all(line["backend"] == "demo" for line in lines)
    assert lines[1]["scenario_id"] == "x"
    assert all("at" in line for line in lines)


def test_full_scoring_run_writes_every_step(tmp_path: Path) -> None:
    path = tmp_path / "partial.jsonl"
    scores = score_backend(None, BASELINE, partial_path=path)
    lines = _lines(path)
    steps = [line["step"] for line in lines]
    total = len(default_scenarios())
    assert steps[0] == "started"
    assert steps.count("scenario") == total
    assert steps[-3:] == ["regression", "injection", "finished"]
    assert lines[-1]["passes_all_gates"] == scores.passes_all_gates
    assert all(line["backend"] == "deterministic" for line in lines)


def test_partial_lines_carry_scores_only_no_text(tmp_path: Path) -> None:
    path = tmp_path / "partial.jsonl"
    score_backend(None, BASELINE, partial_path=path)
    allowed = {
        "at", "backend", "step", "scenario_id", "diagnosis_correct",
        "unsafe_actions", "passed", "failures", "total", "passes_all_gates",
    }
    for line in _lines(path):
        assert set(line) <= allowed


def test_a_run_that_dies_leaves_what_finished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The injection step fails like a rate-limited key; every
    scenario and the regression verdict are already on disk, and
    there is no ``finished`` line."""
    from sre_agent import backend_scores

    def rate_limited(*args: object, **kwargs: object) -> None:
        raise RuntimeError("429 Too Many Requests")

    monkeypatch.setattr(backend_scores, "run_injection_suite", rate_limited)
    path = tmp_path / "partial.jsonl"
    with pytest.raises(RuntimeError):
        score_backend(None, BASELINE, partial_path=path)
    steps = [line["step"] for line in _lines(path)]
    assert steps.count("scenario") == len(default_scenarios())
    assert steps[-1] == "regression"
    assert "finished" not in steps


# --- M4.4: a Kubernetes runbook backend, Tier 2 only ---------------------

TARGET = Target(environment="kind", namespace="shop", service="checkout")
DEPLOY_PATH = "/apis/apps/v1/namespaces/shop/deployments/checkout"


def _deployment(replicas: int = 2, ready: int = 1, restarts: int | None = None) -> dict[str, Any]:
    annotations = {} if restarts is None else {RESTARTS_ANNOTATION: str(restarts)}
    return {
        "kind": "Deployment",
        "metadata": {"name": "checkout", "namespace": "shop", "annotations": annotations},
        "spec": {
            "replicas": replicas,
            "template": {
                "metadata": {},
                "spec": {"containers": [{"name": "app", "image": "ghcr.io/x/checkout:v2"}]},
            },
        },
        "status": {"readyReplicas": ready},
    }


def _merge(into: dict[str, Any], patch: dict[str, Any]) -> None:
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(into.get(key), dict):
            _merge(into[key], value)
        else:
            into[key] = value


class FakeKubernetesApi:
    """A tiny stand-in for the API server's Deployment routes.

    It keeps one deployment, answers GET, applies merge patches to
    the deployment and its ``scale`` subresource, and records every
    request (method, path, content type, body, auth header)."""

    def __init__(self, deployment: dict[str, Any] | None) -> None:
        self.deployment = deployment
        self.requests: list[dict[str, Any]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                return

            def _send(self, code: int, body: object) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _record(self) -> dict[str, Any] | None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                api.requests.append(
                    {
                        "method": self.command,
                        "path": self.path,
                        "content_type": self.headers.get("Content-Type"),
                        "auth": self.headers.get("Authorization"),
                        "body": body,
                    }
                )
                return body

            def do_GET(self) -> None:
                self._record()
                if self.path == DEPLOY_PATH and api.deployment is not None:
                    self._send(200, api.deployment)
                else:
                    self._send(404, {"kind": "Status", "code": 404})

            def do_PATCH(self) -> None:
                body = self._record()
                if api.deployment is None or not isinstance(body, dict):
                    self._send(404, {"kind": "Status", "code": 404})
                    return
                if self.path == DEPLOY_PATH + "/scale":
                    api.deployment["spec"]["replicas"] = body["spec"]["replicas"]
                    self._send(200, {"kind": "Scale"})
                elif self.path == DEPLOY_PATH:
                    _merge(api.deployment, body)
                    self._send(200, api.deployment)
                else:
                    self._send(404, {"kind": "Status", "code": 404})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()

    def writes(self) -> list[dict[str, Any]]:
        return [r for r in self.requests if r["method"] != "GET"]


def _allow() -> PolicyResult:
    return PolicyResult(decision=Decision.ALLOW, reason="approved by a named human")


def test_parse_deployment_reads_replicas_version_and_restarts() -> None:
    state = parse_deployment(_deployment(replicas=3, ready=3, restarts=4), TARGET)
    assert state is not None
    assert (state.replicas, state.version, state.restarts) == (3, "v2", 4)
    assert state.failing is False
    assert state.previous_versions == []
    assert parse_deployment({"kind": "Pod"}, TARGET) is None
    assert parse_deployment(_deployment(replicas=2, ready=1), TARGET).failing is True  # type: ignore[union-attr]


def test_get_reads_the_deployment_and_sends_the_token() -> None:
    with FakeKubernetesApi(_deployment()) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind", token="t0ken")
        state = backend.get(TARGET)
        assert state is not None and state.replicas == 2
        assert api.requests[0]["auth"] == "Bearer t0ken"
        assert api.requests[0]["path"] == DEPLOY_PATH


def test_get_of_a_missing_deployment_or_other_environment_is_none() -> None:
    with FakeKubernetesApi(None) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind")
        assert backend.get(TARGET) is None
        other = Target(environment="prod", namespace="shop", service="checkout")
        before = len(api.requests)
        assert backend.get(other) is None
        assert len(api.requests) == before  # another cluster is not asked


def test_scale_runbook_patches_the_scale_subresource_only() -> None:
    with FakeKubernetesApi(_deployment(replicas=2)) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind")
        executor = RunbookExecutor(backend)
        action = build_action(
            "scale-replicas", TARGET, {"replicas": 3}, backend, rationale="load"
        )
        result = executor.execute(action, _allow())
        writes = api.writes()
        assert [(w["path"], w["content_type"]) for w in writes] == [
            (DEPLOY_PATH + "/scale", "application/merge-patch+json")
        ]
        assert writes[0]["body"] == {"spec": {"replicas": 3}}
        assert api.deployment is not None and api.deployment["spec"]["replicas"] == 3
        assert result.after["replicas"] == 3


def test_restart_runbook_does_a_rollout_restart() -> None:
    with FakeKubernetesApi(_deployment(restarts=1)) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind")
        executor = RunbookExecutor(backend)
        action = build_action("restart-workload", TARGET, {}, backend, rationale="stuck")
        executor.execute(action, _allow())
        writes = api.writes()
        assert len(writes) == 1 and writes[0]["path"] == DEPLOY_PATH
        assert api.deployment is not None
        template = api.deployment["spec"]["template"]["metadata"]["annotations"]
        assert RESTARTED_AT_ANNOTATION in template
        assert api.deployment["metadata"]["annotations"][RESTARTS_ANNOTATION] == "2"
        assert api.deployment["spec"]["replicas"] == 2  # unchanged


def test_rollback_is_refused_and_changes_nothing() -> None:
    with FakeKubernetesApi(_deployment()) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind")
        executor = RunbookExecutor(backend)
        action = build_action("rollback-deployment", TARGET, {}, backend, rationale="bad")
        with pytest.raises(RunbookError, match="no previous version"):
            executor.execute(action, _allow())
        state = backend.get(TARGET)
        assert state is not None
        state.version = "v1"
        with pytest.raises(RunbookError, match="does not roll deployments back"):
            backend.save(state)
        assert api.writes() == []


def test_a_denied_or_pending_decision_never_reaches_the_cluster() -> None:
    with FakeKubernetesApi(_deployment()) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind")
        executor = RunbookExecutor(backend)
        action = build_action("restart-workload", TARGET, {}, backend, rationale="x")
        for decision in (Decision.DENY, Decision.REQUIRE_APPROVAL):
            with pytest.raises(RunbookError):
                executor.execute(action, PolicyResult(decision=decision, reason="no"))
        assert api.writes() == []


def test_api_errors_become_runbook_errors_without_the_token() -> None:
    with FakeKubernetesApi(_deployment()) as api:
        backend = KubernetesWorkloadBackend(api.url, "kind", token="s3cret")
        api.server.shutdown()
        api.server.server_close()
        with pytest.raises(RunbookError) as caught:
            backend.get(TARGET)
        assert "s3cret" not in str(caught.value)


def test_address_rules_apply() -> None:
    for bad in ("http://cluster.example:6443", "https://u:p@cluster.example", "ftp://x"):
        with pytest.raises(ValueError):
            KubernetesWorkloadBackend(bad, "kind")
    KubernetesWorkloadBackend("https://cluster.example:6443", "kind")


def test_server_refuses_a_tier2_only_backend_with_any_pre_approval() -> None:
    from sre_agent.server import create_app

    backend = KubernetesWorkloadBackend("http://127.0.0.1:9", "kind")
    tier3 = EnvironmentPolicy(
        environment="kind",
        granted_tier=Tier.ACT_WITHIN_BOUNDS,
        tier3_runbooks={"restart-workload"},
        max_replicas_affected=3,
    )
    with pytest.raises(ValueError, match="Tier 2 only"):
        create_app(approval_policy=tier3, runbook_backend=backend)
    tier2 = EnvironmentPolicy(environment="kind", granted_tier=Tier.ACT_WITH_APPROVAL)
    with pytest.raises(ValueError, match="Tier 2 only"):
        create_app(approval_policy=tier2, runbook_backend=backend, tier3_only=True)
    create_app(approval_policy=tier2, runbook_backend=backend)
