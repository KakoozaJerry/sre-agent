"""Ingestion: alerts become incidents, copies do not, groups share.

The intake caps (finding F-02, fixed after v0.1.0) are pinned here
too: payload, metadata and store bounds refuse oversize work with
a clear error instead of growing memory without a limit.
"""

import pytest
from pydantic import ValidationError

from sre_agent.ingestion import (
    MAX_ALERTS_PER_PAYLOAD,
    MAX_METADATA_ENTRIES,
    AlertmanagerPayload,
    GenericAlertPayload,
    IncidentStore,
    IngestionLimitError,
    fingerprint_for_labels,
    normalize_alertmanager,
    normalize_generic,
)
from sre_agent.models import IncidentStatus


def _alertmanager_payload(**overrides) -> AlertmanagerPayload:
    body: dict = {
        "status": "firing",
        "commonLabels": {"environment": "demo", "namespace": "shop"},
        "commonAnnotations": {},
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "HighErrorRate",
                    "service": "checkout",
                    "severity": "critical",
                },
                "annotations": {"summary": "Checkout errors are above 10%"},
                "startsAt": "2026-11-08T20:00:00Z",
                "fingerprint": "abc123",
            }
        ],
    }
    body.update(overrides)
    return AlertmanagerPayload(**body)


def _generic(**overrides) -> GenericAlertPayload:
    body: dict = {
        "alert_name": "HighErrorRate",
        "service": "checkout",
        "namespace": "shop",
        "environment": "demo",
        "severity": "critical",
        "summary": "Checkout errors are above 10%",
        "fingerprint": "abc123",
    }
    body.update(overrides)
    return GenericAlertPayload(**body)


def test_alertmanager_payload_normalises():
    alerts = normalize_alertmanager(_alertmanager_payload())
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.alert_name == "HighErrorRate"
    assert alert.target.service == "checkout"
    assert alert.target.namespace == "shop"  # from commonLabels
    assert alert.target.environment == "demo"
    assert alert.severity == "critical"
    assert alert.title == "Checkout errors are above 10%"
    assert alert.fingerprint == "abc123"
    assert alert.source == "alertmanager"


def test_missing_fingerprint_is_made_from_labels_and_is_stable():
    labels = {"alertname": "HighErrorRate", "service": "checkout"}
    assert fingerprint_for_labels(labels) == fingerprint_for_labels(dict(labels))
    changed = {**labels, "service": "payments"}
    assert fingerprint_for_labels(labels) != fingerprint_for_labels(changed)


def test_first_firing_alert_opens_incident_in_triaging():
    store = IncidentStore()
    result = store.ingest(normalize_generic(_generic()))
    assert result.created is True
    assert result.incident is not None
    assert result.incident.status is IncidentStatus.TRIAGING
    assert result.incident.title == "Checkout errors are above 10%"
    assert len(result.incident.evidence) == 1
    assert result.incident.evidence[0].kind == "alert"


def test_same_alert_again_is_a_duplicate_not_a_new_incident():
    store = IncidentStore()
    first = store.ingest(normalize_generic(_generic()))
    second = store.ingest(normalize_generic(_generic()))
    assert first.incident is not None and second.incident is not None
    assert second.duplicate is True
    assert second.created is False
    assert second.incident.id == first.incident.id
    assert len(store.list_incidents()) == 1
    assert store.duplicate_count(first.incident.id) == 1


def test_different_alert_same_target_and_name_is_grouped():
    store = IncidentStore()
    first = store.ingest(normalize_generic(_generic()))
    other = store.ingest(normalize_generic(_generic(fingerprint="def456")))
    assert first.incident is not None and other.incident is not None
    assert other.grouped is True
    assert other.incident.id == first.incident.id
    assert len(store.list_incidents()) == 1
    # The grouped alert is kept as evidence on the shared incident.
    assert len(first.incident.evidence) == 2


def test_different_service_opens_a_separate_incident():
    store = IncidentStore()
    store.ingest(normalize_generic(_generic()))
    other = store.ingest(
        normalize_generic(_generic(service="payments", fingerprint="zzz999"))
    )
    assert other.created is True
    assert len(store.list_incidents()) == 2


def test_resolved_alert_resolves_the_incident_and_closes_the_group():
    store = IncidentStore()
    opened = store.ingest(normalize_generic(_generic()))
    closed = store.ingest(normalize_generic(_generic(status="resolved")))
    assert opened.incident is not None and closed.incident is not None
    assert closed.resolved is True
    assert closed.incident.id == opened.incident.id
    assert closed.incident.status is IncidentStatus.RESOLVED
    # After the group closes, a new firing opens a fresh incident.
    reopened = store.ingest(normalize_generic(_generic()))
    assert reopened.created is True
    assert reopened.incident is not None
    assert reopened.incident.id != opened.incident.id


def test_resolved_alert_with_no_open_incident_is_a_no_op():
    store = IncidentStore()
    result = store.ingest(normalize_generic(_generic(status="resolved")))
    assert result.incident is None
    assert store.list_incidents() == []


def test_alertmanager_end_to_end_opens_one_incident():
    store = IncidentStore()
    results = [
        store.ingest(a) for a in normalize_alertmanager(_alertmanager_payload())
    ]
    assert results[0].created is True
    assert len(store.list_incidents()) == 1


# --- F-02: intake caps ---


def test_alertmanager_payload_over_the_alert_cap_is_refused():
    one_alert = {
        "status": "firing",
        "labels": {"alertname": "HighErrorRate", "service": "checkout"},
        "fingerprint": "abc123",
    }
    with pytest.raises(ValidationError):
        _alertmanager_payload(
            alerts=[one_alert] * (MAX_ALERTS_PER_PAYLOAD + 1)
        )


def test_too_many_labels_on_one_alert_are_refused():
    labels = {f"label{i}": "x" for i in range(MAX_METADATA_ENTRIES + 1)}
    with pytest.raises(ValidationError):
        _generic(labels=labels)


def test_an_overlong_label_value_is_refused():
    with pytest.raises(ValidationError):
        _generic(labels={"note": "x" * 1001})


def test_an_overlong_summary_is_refused():
    with pytest.raises(ValidationError):
        _generic(summary="x" * 1001)


def test_a_full_store_refuses_a_new_incident_but_still_counts_duplicates():
    store = IncidentStore(max_incidents=1)
    store.ingest(normalize_generic(_generic()))
    # A repeat of the same alert adds nothing new, so it still works.
    again = store.ingest(normalize_generic(_generic()))
    assert again.duplicate is True
    with pytest.raises(IngestionLimitError):
        store.ingest(
            normalize_generic(_generic(service="payments", fingerprint="zzz999"))
        )
    assert len(store.list_incidents()) == 1


def test_grouped_alerts_stop_at_the_evidence_cap():
    store = IncidentStore(max_evidence_per_incident=1)
    store.ingest(normalize_generic(_generic()))
    with pytest.raises(IngestionLimitError):
        store.ingest(normalize_generic(_generic(fingerprint="def456")))


def test_a_resolve_found_by_fingerprint_closes_the_incident_group_too():
    """A resolve whose group key drifted must still close the group."""
    store = IncidentStore()
    opened = store.ingest(normalize_generic(_generic()))
    closed = store.ingest(
        normalize_generic(_generic(status="resolved", alert_name="HighErrorRenamed"))
    )
    assert opened.incident is not None and closed.resolved is True
    # A new firing for the original group opens a fresh incident
    # instead of being absorbed into the resolved one.
    again = store.ingest(normalize_generic(_generic(fingerprint="new-fp")))
    assert again.created is True
    assert again.incident is not None
    assert again.incident.id != opened.incident.id
    assert again.incident.status is IncidentStatus.TRIAGING


# --- B1: a stale group index must not crash or absorb alerts ---


def _plant_stale_group(store: IncidentStore, incident_id: str) -> None:
    """Point the group index at *incident_id*, as a drifted restore could."""
    alert = normalize_generic(_generic())
    store._active_by_group[alert.group_key] = incident_id


def test_firing_alert_ignores_a_group_index_pointing_at_nothing():
    store = IncidentStore()
    _plant_stale_group(store, "missing-incident")
    result = store.ingest(normalize_generic(_generic(fingerprint="new-fp")))
    assert result.created is True
    assert result.incident is not None
    assert result.incident.status is IncidentStatus.TRIAGING


def test_firing_alert_is_not_grouped_into_a_resolved_incident():
    store = IncidentStore()
    opened = store.ingest(normalize_generic(_generic()))
    store.ingest(normalize_generic(_generic(status="resolved")))
    assert opened.incident is not None
    _plant_stale_group(store, opened.incident.id)
    evidence_before = len(opened.incident.evidence)
    result = store.ingest(normalize_generic(_generic(fingerprint="new-fp")))
    assert result.created is True
    assert result.incident is not None
    assert result.incident.id != opened.incident.id
    assert len(opened.incident.evidence) == evidence_before


def test_resolved_alert_ignores_a_group_index_pointing_at_nothing():
    store = IncidentStore()
    _plant_stale_group(store, "missing-incident")
    result = store.ingest(normalize_generic(_generic(status="resolved")))
    assert result.incident is None
    # The stale entry is gone, so the next firing opens cleanly.
    again = store.ingest(normalize_generic(_generic(fingerprint="new-fp")))
    assert again.created is True


def test_resolved_alert_for_an_already_resolved_group_is_a_no_op():
    store = IncidentStore()
    opened = store.ingest(normalize_generic(_generic()))
    store.ingest(normalize_generic(_generic(status="resolved")))
    assert opened.incident is not None
    _plant_stale_group(store, opened.incident.id)
    result = store.ingest(
        normalize_generic(_generic(status="resolved", fingerprint="other-fp"))
    )
    assert result.incident is None
    assert opened.incident.status is IncidentStatus.RESOLVED
