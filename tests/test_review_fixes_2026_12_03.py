"""Regression tests for fixes from the 2026-12-03 code review."""

from __future__ import annotations

import pytest

from sre_agent.ingestion import (
    GenericAlertPayload,
    IncidentStore,
    normalize_generic,
)
from sre_agent.server import create_app
from sre_agent.tools import redact_secrets

# --- R1: labelled secrets with quoted keys and cloud key names ---


@pytest.mark.parametrize(
    ("line", "secret"),
    [
        ('{"password": "hunter2", "level": "ERROR"}', "hunter2"),
        ("{'api_key': 'abc123def'}", "abc123def"),
        ('{"client_secret":"zzz-top"}', "zzz-top"),
        ('"token" : "tok-998877"', "tok-998877"),
        ("aws_secret_access_key=AbCd/123+xyz", "AbCd/123+xyz"),
        ("storage access_key: s3cr3tvalue", "s3cr3tvalue"),
    ],
)
def test_quoted_and_cloud_key_secrets_are_redacted(line, secret):
    cleaned = redact_secrets(line)
    assert secret not in cleaned
    assert "[redacted]" in cleaned


def test_quoted_key_redaction_keeps_the_rest_of_a_json_line():
    cleaned = redact_secrets('{"password": "hunter2", "level": "ERROR"}')
    assert cleaned == '{"password": "[redacted]", "level": "ERROR"}'


@pytest.mark.parametrize(
    "line",
    ['{"level": "ERROR"}', "token_count=5 ok", "Server=db;Database=app"],
)
def test_ordinary_fields_are_left_alone(line):
    assert redact_secrets(line) == line


# --- R2: alert text is cleaned before it reaches the incident ---


def test_alert_summary_secrets_are_redacted_in_evidence_and_title():
    store = IncidentStore()
    payload = GenericAlertPayload(
        alert_name="DbAuthFailing",
        service="checkout",
        namespace="shop",
        summary="login failed for postgres://app:hunter2@db/app password=hunter2",
    )
    result = store.ingest(normalize_generic(payload))
    incident = result.incident
    assert incident is not None
    assert "hunter2" not in incident.title
    assert all("hunter2" not in ev.summary for ev in incident.evidence)
    # The rest of the alert text is kept as data.
    assert "login failed" in incident.evidence[0].summary


def test_grouped_alert_evidence_is_redacted_too():
    store = IncidentStore()
    first = GenericAlertPayload(
        alert_name="DbAuthFailing", service="checkout", fingerprint="a"
    )
    second = GenericAlertPayload(
        alert_name="DbAuthFailing",
        service="checkout",
        fingerprint="b",
        summary="token=leaked-123",
    )
    store.ingest(normalize_generic(first))
    result = store.ingest(normalize_generic(second))
    assert result.grouped
    assert result.incident is not None
    assert all("leaked-123" not in ev.summary for ev in result.incident.evidence)


# --- R3: the API token cannot double as an approver token ---


def test_approver_token_equal_to_api_token_is_refused():
    with pytest.raises(ValueError, match="must differ from the API token"):
        create_app(
            auth_token="shared-token",
            approver_tokens={"shared-token": "Abraham"},
        )


def test_distinct_approver_and_api_tokens_are_accepted():
    create_app(
        auth_token="api-token",
        approver_tokens={"approver-token": "Abraham"},
    )
