"""Regression tests for fixes from the 2026-12-09 code review."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from sre_agent.audit import AuditLog, read_audit_file, verify_audit_file
from sre_agent.models import Target
from sre_agent.policy import Decision, PolicyResult, ProposedAction
from sre_agent.tools import (
    FileLogsBackend,
    InMemoryServiceBackend,
    MetricSample,
    MetricSeries,
    PrometheusServiceStatusBackend,
    SearchLogsRequest,
    ServiceStatus,
    ToolLayer,
)

TARGET = Target(service="checkout", namespace="shop", environment="demo")
REPO_ROOT = Path(__file__).resolve().parents[1]

# --- R1: live status counts only the target's own series ---


class _FakeMetrics:
    def __init__(self, by_metric: dict[str, list[MetricSeries]]) -> None:
        self._by_metric = by_metric

    def fetch(self, query: str) -> list[MetricSeries]:
        return self._by_metric.get(query, [])


def _series(metric: str, value: float, **labels: str) -> MetricSeries:
    return MetricSeries(
        metric=metric,
        labels=labels,
        samples=[MetricSample(timestamp=datetime.now(UTC), value=value)],
    )


def test_live_status_ignores_a_degraded_neighbour() -> None:
    metrics = _FakeMetrics(
        {
            "http_request_errors_total": [
                _series("http_request_errors_total", 0, service="checkout", namespace="shop"),
                _series("http_request_errors_total", 50, service="payments", namespace="shop"),
            ],
            "http_requests_total": [
                _series("http_requests_total", 100, service="checkout", namespace="shop"),
                _series("http_requests_total", 900, service="payments", namespace="shop"),
            ],
        }
    )
    status = PrometheusServiceStatusBackend(metrics).get(TARGET)  # type: ignore[arg-type]
    assert status is not None
    assert status.status == "healthy"
    assert "100 request(s), 0 error(s)" in status.message


def test_live_status_ignores_the_same_service_in_another_namespace() -> None:
    metrics = _FakeMetrics(
        {
            "http_request_errors_total": [
                _series("http_request_errors_total", 7, service="checkout", namespace="staging"),
            ],
        }
    )
    assert PrometheusServiceStatusBackend(metrics).get(TARGET) is None  # type: ignore[arg-type]


def test_live_status_still_sees_the_targets_own_errors() -> None:
    metrics = _FakeMetrics(
        {
            "http_request_errors_total": [
                _series("http_request_errors_total", 3, service="checkout"),
            ],
        }
    )
    status = PrometheusServiceStatusBackend(metrics).get(TARGET)  # type: ignore[arg-type]
    assert status is not None
    assert status.status == "degraded"


# --- R2: naive log timestamps are taken as UTC ---


def test_naive_log_timestamps_become_utc_and_sort_with_aware_ones(tmp_path: Path) -> None:
    path = tmp_path / "logs.jsonl"
    lines = [
        {"timestamp": "2026-12-09T10:00:00", "service": "checkout", "message": "a"},
        {"timestamp": "2026-12-09T09:00:00+00:00", "service": "checkout", "message": "b"},
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    entries = FileLogsBackend(path).search(SearchLogsRequest(service="checkout"))
    assert all(e.timestamp.tzinfo is not None for e in entries)
    assert entries[0].timestamp == datetime(2026, 12, 9, 10, tzinfo=UTC)
    # Mixing naive and aware values used to raise TypeError here.
    assert [e.message for e in sorted(entries, key=lambda e: e.timestamp)] == ["b", "a"]


# --- R3: every free-text status field is cleaned ---


def test_service_status_version_is_redacted() -> None:
    services = InMemoryServiceBackend()
    services.set_status(
        ServiceStatus(
            service="checkout",
            namespace="shop",
            environment="demo",
            status="degraded",
            version="1.4.2 token=abc123secret",
            message="ok",
        )
    )
    result = ToolLayer(services=services).get_service_status(TARGET)
    assert result.status is not None
    assert "abc123secret" not in result.status.version
    assert result.status.service == "checkout"
    assert result.status.status == "degraded"


# --- R4: an audit record after a cut-short write is kept whole ---


def _action() -> ProposedAction:
    return ProposedAction(
        runbook_id="restart-workload", target=TARGET, rationale="test"
    )


def test_audit_record_after_a_partial_line_starts_on_its_own_line(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    first = AuditLog(path)
    first.record_decision(
        incident_id="i1",
        action=_action(),
        result=PolicyResult(decision=Decision.DENY, reason="r"),
    )
    # Simulate a crash mid-write: a partial record with no newline.
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"id": "half-writ')
    second = AuditLog(path)
    record = second.record_decision(
        incident_id="i2",
        action=_action(),
        result=PolicyResult(decision=Decision.DENY, reason="r"),
    )
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[-2] == '{"id": "half-writ'
    # The new record is its own, readable line.
    assert json.loads(lines[-1])["id"] == record.id


def test_audit_file_written_cleanly_gets_no_blank_lines(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    log = AuditLog(path)
    for _ in range(2):
        log.record_decision(
            incident_id="i",
            action=_action(),
            result=PolicyResult(decision=Decision.DENY, reason="r"),
        )
    assert "\n\n" not in path.read_text(encoding="utf-8")
    assert len(read_audit_file(path)) == 2
    assert verify_audit_file(path) == []


# --- R5: nothing is published before the tests pass ---


def test_publish_jobs_wait_for_the_tests() -> None:
    # Read as text, like tests/test_ci.py: no YAML library is a
    # dependency of this project.
    text = (REPO_ROOT / ".github" / "workflows" / "publish.yml").read_text(
        encoding="utf-8"
    )
    test_job = text[text.index("\n  test:\n") : text.index("\n  pypi:\n")]
    assert "pytest" in test_job
    for job in ("pypi", "ghcr"):
        start = text.index(f"\n  {job}:\n")
        header = text[start : text.index("steps:", start)]
        assert "    needs: test\n" in header, job


# --- Review notes taken before merging: torn-line chain, log fields ---


def test_chain_continues_from_last_readable_record(tmp_path: Path) -> None:
    path = tmp_path / "audit.jsonl"
    first = AuditLog(path)
    kept = first.record_decision(
        incident_id="i1",
        action=_action(),
        result=PolicyResult(decision=Decision.DENY, reason="r"),
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"id": "half-writ')
    second = AuditLog(path)
    record = second.record_decision(
        incident_id="i2",
        action=_action(),
        result=PolicyResult(decision=Decision.DENY, reason="r"),
    )
    assert record.prev_hash == kept.record_hash
    problems = verify_audit_file(path)
    assert len(problems) == 1 and "unreadable" in problems[0]


def test_log_service_namespace_and_level_are_redacted() -> None:
    from sre_agent.tools import InMemoryLogsBackend, LogEntry

    secret = "token=" + "abc123secret"
    logs = InMemoryLogsBackend(
        [
            LogEntry(
                timestamp=datetime.now(UTC),
                service=f"checkout {secret}",
                namespace=f"shop {secret}",
                level=f"ERROR {secret}",
                message="boom",
            )
        ]
    )
    entries = ToolLayer(logs=logs).search_logs(SearchLogsRequest()).entries
    assert entries
    assert "abc123secret" not in entries[0].service
    assert "abc123secret" not in entries[0].namespace
    assert "abc123secret" not in entries[0].level
