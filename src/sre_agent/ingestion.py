"""Alert ingestion: turn webhook payloads into incidents.

Two webhook shapes are understood:

- **Alertmanager.** The payload Prometheus Alertmanager sends: a list of
  alerts with labels, annotations, a start time and a fingerprint.
- **Generic.** One simple alert as a small JSON object, for tools that
  do not speak Alertmanager's shape.

What happens to an alert, in plain words:

- **Dedupe.** The same alert (same fingerprint) firing again while its
  incident is still open is a copy. A copy never opens a second
  incident; it is counted on the incident it belongs to.
- **Grouping.** A different alert (a different fingerprint) for the
  same target and the same alert name, while an incident for them is
  still open, belongs to that incident. It is added as evidence.
- **Resolving.** When a "resolved" alert arrives for an open incident,
  the incident is resolved and its group closes, so the next firing
  opens a fresh incident.

Alert text is data, never instructions. Labels and annotations are
stored as evidence only; nothing in them is ever run or obeyed. See
docs/safety-model.md for why that matters.

Intake limits (security finding F-02, fixed after v0.1.0): every
payload is bounded before it can grow the store — at most
``MAX_ALERTS_PER_PAYLOAD`` alerts in one Alertmanager payload, at
most ``MAX_METADATA_ENTRIES`` labels or annotations on one alert,
each label or annotation key and value length-capped, and short
fields (names, summaries) length-capped too. The store itself is
bounded: at most ``MAX_INCIDENTS`` incidents held, and at most
``MAX_EVIDENCE_PER_INCIDENT`` evidence records on one incident.
Past a store cap, ingestion raises :class:`IngestionLimitError`
and the server answers with a clear error instead of accepting
the work. The caps bound how much memory a flood — hostile, or a
broken sender retrying — can make the server hold. A per-sender
rate limit was not added; that is stated plainly in the review.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field, field_validator

from .logging_config import get_logger
from .models import Evidence, Incident, IncidentStatus, Target
from .tools import redact_secrets

if TYPE_CHECKING:
    from .approvals import PendingAction

log = get_logger(__name__)

FIRING = "firing"
RESOLVED = "resolved"

# Intake limits (F-02). Plain numbers, named once, here.
MAX_ALERTS_PER_PAYLOAD = 100
MAX_METADATA_ENTRIES = 50
MAX_METADATA_KEY_LENGTH = 100
MAX_METADATA_VALUE_LENGTH = 1000
MAX_SHORT_TEXT_LENGTH = 200
MAX_SUMMARY_LENGTH = 1000
MAX_INCIDENTS = 1000
MAX_EVIDENCE_PER_INCIDENT = 200


class IngestionLimitError(Exception):
    """A store intake cap was reached; the alert was not accepted."""


def _check_metadata(values: dict[str, str]) -> dict[str, str]:
    """Bound one labels/annotations dict: count, key and value size."""
    if len(values) > MAX_METADATA_ENTRIES:
        raise ValueError(
            f"too many labels/annotations: {len(values)} > {MAX_METADATA_ENTRIES}"
        )
    for key, value in values.items():
        if len(key) > MAX_METADATA_KEY_LENGTH:
            raise ValueError("a label/annotation key is too long")
        if len(value) > MAX_METADATA_VALUE_LENGTH:
            raise ValueError("a label/annotation value is too long")
    return values


class IncomingAlert(BaseModel):
    """One alert, normalised into the same shape whatever sent it."""

    fingerprint: str
    alert_name: str
    title: str
    target: Target
    severity: str = "unknown"
    status: str = FIRING
    source: str  # "alertmanager" or "generic"
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime | None = None

    @property
    def group_key(self) -> tuple[str, str, str, str]:
        """Alerts that share a target and a name belong to one incident."""
        return (
            self.target.environment,
            self.target.namespace,
            self.target.service,
            self.alert_name,
        )


class AlertmanagerAlert(BaseModel):
    """One alert inside an Alertmanager payload."""

    model_config = {"populate_by_name": True}

    status: str = Field(default=FIRING, max_length=MAX_SHORT_TEXT_LENGTH)
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime | None = Field(default=None, alias="startsAt")
    fingerprint: str = Field(default="", max_length=MAX_SHORT_TEXT_LENGTH)

    @field_validator("labels", "annotations")
    @classmethod
    def _metadata_is_bounded(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_metadata(v)


class AlertmanagerPayload(BaseModel):
    """The webhook body Alertmanager sends."""

    model_config = {"populate_by_name": True}

    status: str = Field(default=FIRING, max_length=MAX_SHORT_TEXT_LENGTH)
    common_labels: dict[str, str] = Field(default_factory=dict, alias="commonLabels")
    common_annotations: dict[str, str] = Field(
        default_factory=dict, alias="commonAnnotations"
    )
    alerts: list[AlertmanagerAlert] = Field(
        default_factory=list, max_length=MAX_ALERTS_PER_PAYLOAD
    )

    @field_validator("common_labels", "common_annotations")
    @classmethod
    def _common_metadata_is_bounded(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_metadata(v)


class GenericAlertPayload(BaseModel):
    """The simple webhook body: one alert, plain fields."""

    alert_name: str = Field(max_length=MAX_SHORT_TEXT_LENGTH)
    service: str = Field(min_length=1, max_length=MAX_SHORT_TEXT_LENGTH)
    namespace: str = Field(default="default", min_length=1, max_length=MAX_SHORT_TEXT_LENGTH)
    environment: str = Field(default="demo", min_length=1, max_length=MAX_SHORT_TEXT_LENGTH)
    severity: str = Field(default="unknown", max_length=MAX_SHORT_TEXT_LENGTH)
    status: str = Field(default=FIRING, max_length=MAX_SHORT_TEXT_LENGTH)
    fingerprint: str = Field(default="", max_length=MAX_SHORT_TEXT_LENGTH)
    summary: str = Field(default="", max_length=MAX_SUMMARY_LENGTH)
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    starts_at: datetime | None = None

    @field_validator("labels", "annotations")
    @classmethod
    def _metadata_is_bounded(cls, v: dict[str, str]) -> dict[str, str]:
        return _check_metadata(v)


def fingerprint_for_labels(labels: dict[str, str]) -> str:
    """Make a stable fingerprint from labels when the sender gave none.

    The same labels always make the same fingerprint, so a repeated
    alert is recognised as a copy.
    """
    canonical = json.dumps(labels, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _one_line(text: str) -> str:
    """Collapse all whitespace, newlines included, to single spaces.

    Alert text ends up in Markdown postmortems and model prompts; a
    newline in it would let the alert sender start a section of
    their own (a forged "approved by" line, a fake evidence entry).
    """
    return " ".join(text.split())


def _title_for(alert_name: str, service: str, annotations: dict[str, str]) -> str:
    return (
        _one_line(annotations.get("summary") or "")
        or _one_line(annotations.get("description") or "")
        or _one_line(f"{alert_name} on {service}")
    )


def normalize_alertmanager(
    payload: AlertmanagerPayload, default_environment: str = "demo"
) -> list[IncomingAlert]:
    """Turn an Alertmanager payload into a list of incoming alerts."""
    incoming: list[IncomingAlert] = []
    for alert in payload.alerts:
        labels = {**payload.common_labels, **alert.labels}
        annotations = {**payload.common_annotations, **alert.annotations}
        alert_name = labels.get("alertname", "unknown")
        service = labels.get("service") or labels.get("job") or "unknown"
        target = Target(
            # An empty label falls back like a missing one; an empty
            # target field would fail Incident validation with a 500.
            environment=labels.get("environment") or default_environment,
            namespace=labels.get("namespace") or "default",
            service=service,
        )
        incoming.append(
            IncomingAlert(
                fingerprint=alert.fingerprint or fingerprint_for_labels(labels),
                alert_name=alert_name,
                title=_title_for(alert_name, service, annotations),
                target=target,
                severity=labels.get("severity", "unknown"),
                status=alert.status or payload.status,
                source="alertmanager",
                labels=labels,
                annotations=annotations,
                starts_at=alert.starts_at,
            )
        )
    return incoming


def normalize_generic(payload: GenericAlertPayload) -> IncomingAlert:
    """Turn a generic webhook body into one incoming alert."""
    labels = {
        "alertname": payload.alert_name,
        "service": payload.service,
        "namespace": payload.namespace,
        "environment": payload.environment,
        "severity": payload.severity,
        **payload.labels,
    }
    annotations = dict(payload.annotations)
    if payload.summary and "summary" not in annotations:
        annotations["summary"] = payload.summary
    return IncomingAlert(
        fingerprint=payload.fingerprint or fingerprint_for_labels(labels),
        alert_name=payload.alert_name,
        title=_title_for(payload.alert_name, payload.service, annotations),
        target=Target(
            environment=payload.environment,
            namespace=payload.namespace,
            service=payload.service,
        ),
        severity=payload.severity,
        status=payload.status,
        source="generic",
        labels=labels,
        annotations=annotations,
        starts_at=payload.starts_at,
    )


class IngestResult(BaseModel):
    """What ingestion did with one alert."""

    incident: Incident | None = None
    created: bool = False
    duplicate: bool = False
    grouped: bool = False
    resolved: bool = False
    # One instance of a grouped incident recovered, but others are
    # still firing, so the incident stays open (ROADMAP M1.7).
    instance_recovered: bool = False


class IncidentStore:
    """Keeps incidents in memory and decides what each new alert means.

    This is the small store interface the plan talks about: webhooks
    and (later) tools talk to this class, so swapping the memory here
    for SQLite later does not change the webhook shapes. That swap
    now exists: ``storage.SQLiteIncidentStore`` keeps the same
    interface and adds persistence behind it (see ``storage.py``).

    The interface now also carries the two hooks a persistent store
    needs and an in-memory store can answer trivially:

    - ``save(incident)`` — an incident changed outside ingestion
      (a diagnosis was written on it, a fix ran on it): keep the
      change. In memory the record is already the object held, so
      this only makes sure it is in the store; a database store
      writes it through.
    - ``load_approvals()`` / ``save_approval(pending, decision)`` —
      the server's pending approvals, so a database-backed server
      can restore them after a restart. In memory there is nothing
      extra to load or write: the server's own dicts are the record,
      and they are lost on restart, exactly as before.
    """

    def __init__(
        self,
        max_incidents: int = MAX_INCIDENTS,
        max_evidence_per_incident: int = MAX_EVIDENCE_PER_INCIDENT,
    ) -> None:
        self._max_incidents = max_incidents
        self._max_evidence_per_incident = max_evidence_per_incident
        self._incidents: dict[str, Incident] = {}
        self._active_by_group: dict[tuple[str, str, str, str], str] = {}
        self._incident_by_fingerprint: dict[str, str] = {}
        self._duplicate_counts: dict[str, int] = {}
        # The server's sync endpoints run in a threadpool; ingest is a
        # check-then-insert, so two alerts for one group racing through
        # it would open two incidents. Re-entrant so a subclass can hold
        # it around its own write-through.
        self._lock = threading.RLock()

    def list_incidents(self) -> list[Incident]:
        return list(self._incidents.values())

    def get(self, incident_id: str) -> Incident | None:
        return self._incidents.get(incident_id)

    def duplicate_count(self, incident_id: str) -> int:
        return self._duplicate_counts.get(incident_id, 0)

    def save(self, incident: Incident) -> None:
        """Keep a change made to *incident* outside ingestion.

        In memory this is almost a no-op — the store already holds
        this exact object — but it is the hook a persistent store
        overrides to write the change through, and callers (the
        server, after a diagnosis or a run) must call it rather
        than assume their mutation was kept.
        """
        self._incidents[incident.id] = incident

    def load_approvals(
        self,
    ) -> tuple[dict[str, PendingAction], dict[str, str]]:
        """Pending approvals a previous run of the server left behind.

        An in-memory store kept none across a restart, so there is
        nothing to restore.
        """
        return {}, {}

    def save_approval(
        self, pending: PendingAction, decision: str | None
    ) -> None:
        """Keep one pending approval (and its decision, if decided).

        In memory the server's own dicts are the record, so there
        is nothing extra to write; a database store persists the
        pending action so a restart restores it.
        """

    def ingest(self, alert: IncomingAlert) -> IngestResult:
        with self._lock:
            if alert.status == RESOLVED:
                return self._resolve(alert)
            return self._fire(alert)

    def _fire(self, alert: IncomingAlert) -> IngestResult:
        known_id = self._incident_by_fingerprint.get(alert.fingerprint)
        if known_id is not None and known_id in self._incidents:
            incident = self._incidents[known_id]
            # The sender picks the fingerprint, so a reused one must
            # not fold an alert for another target into this incident.
            if (
                incident.status is not IncidentStatus.RESOLVED
                and incident.target == alert.target
            ):
                self._duplicate_counts[incident.id] = (
                    self._duplicate_counts.get(incident.id, 0) + 1
                )
                log.info(
                    "duplicate alert counted for incident %s (fingerprint %s)",
                    incident.id,
                    alert.fingerprint,
                )
                return IngestResult(incident=incident, duplicate=True)

        grouped_id = self._active_by_group.get(alert.group_key)
        if grouped_id is not None:
            incident = self._incidents[grouped_id]
            if len(incident.evidence) >= self._max_evidence_per_incident:
                raise IngestionLimitError(
                    f"incident {incident.id} already holds "
                    f"{self._max_evidence_per_incident} evidence records; "
                    "grouped alert refused"
                )
            incident.add_evidence(self._evidence_for(alert))
            self._incident_by_fingerprint[alert.fingerprint] = incident.id
            log.info("alert grouped into incident %s", incident.id)
            return IngestResult(incident=incident, grouped=True)

        if len(self._incidents) >= self._max_incidents:
            raise IngestionLimitError(
                f"incident store is full ({self._max_incidents} incidents); "
                "new incident refused"
            )
        # The title comes from the sender's annotations; clean it the
        # same way tool output is cleaned before it is stored, shown
        # or handed to a diagnosis backend.
        incident = Incident(title=redact_secrets(alert.title), target=alert.target)
        # Ingestion hands the incident straight to triage: the agent
        # has started looking at it. This also makes a later
        # "resolved" alert a legal closing move.
        incident.transition(IncidentStatus.TRIAGING)
        incident.add_evidence(self._evidence_for(alert))
        self._incidents[incident.id] = incident
        self._active_by_group[alert.group_key] = incident.id
        self._incident_by_fingerprint[alert.fingerprint] = incident.id
        log.info("incident %s opened from %s alert", incident.id, alert.source)
        return IngestResult(incident=incident, created=True)

    def _resolve(self, alert: IncomingAlert) -> IngestResult:
        incident_id = self._active_by_group.get(alert.group_key)
        if incident_id is None:
            incident_id = self._incident_by_fingerprint.get(alert.fingerprint)
            if incident_id is not None:
                candidate = self._incidents.get(incident_id)
                if (
                    candidate is None
                    or candidate.status is IncidentStatus.RESOLVED
                    # A reused fingerprint must not close another
                    # target's incident.
                    or candidate.target != alert.target
                ):
                    incident_id = None
        if incident_id is None:
            log.info("resolved alert with no open incident; nothing to close")
            return IngestResult()

        incident = self._incidents[incident_id]
        # A grouped incident can hold several firing instances (two
        # pods raising the same alert), each with its own
        # fingerprint. One instance recovering drops only that
        # fingerprint; the incident resolves when the last one goes.
        # A resolved alert whose fingerprint the incident never saw
        # (a sender with no stable per-instance fingerprint) still
        # resolves the whole incident, as before.
        firing = [
            fp for fp, iid in self._incident_by_fingerprint.items() if iid == incident.id
        ]
        if alert.fingerprint in firing and len(firing) > 1:
            del self._incident_by_fingerprint[alert.fingerprint]
            log.info(
                "one instance of incident %s recovered; %d still firing",
                incident.id,
                len(firing) - 1,
            )
            return IngestResult(incident=incident, instance_recovered=True)
        if incident.status is IncidentStatus.OPEN:
            incident.transition(IncidentStatus.TRIAGING)
        incident.transition(IncidentStatus.RESOLVED)
        # Close the group: the next firing opens a fresh incident.
        # The incident may have been found by fingerprint under a
        # different group key (a renamed rule, drifted labels), so
        # drop every group entry pointing at it, not only this
        # alert's — otherwise later firings group into a RESOLVED
        # incident and are never diagnosed.
        stale_groups = [
            key for key, iid in self._active_by_group.items() if iid == incident.id
        ]
        for key in stale_groups:
            del self._active_by_group[key]
        stale = [
            fp for fp, iid in self._incident_by_fingerprint.items() if iid == incident.id
        ]
        for fp in stale:
            del self._incident_by_fingerprint[fp]
        log.info("incident %s resolved by alert", incident.id)
        return IngestResult(incident=incident, resolved=True)

    @staticmethod
    def _evidence_for(alert: IncomingAlert) -> Evidence:
        return Evidence(
            kind="alert",
            query=f"webhook:{alert.source} fingerprint:{alert.fingerprint}",
            # Alert text is telemetry like any tool result: secrets
            # in a summary or description annotation are cleaned
            # before they reach the incident record (finding F-03).
            summary=redact_secrets(
                _one_line(f"{alert.alert_name} ({alert.severity}): {alert.title}")
            ),
        )
