"""Alert ingestion: turn webhook payloads into incidents.

Three webhook shapes are understood:

- **Alertmanager.** The payload Prometheus Alertmanager sends: a list of
  alerts with labels, annotations, a start time and a fingerprint.
- **Generic.** One simple alert as a small JSON object, for tools that
  do not speak Alertmanager's shape.
- **Azure Monitor.** One alert in Azure Monitor's common alert schema
  (``schemaId`` ``azureMonitorCommonAlertSchema``), the body an Azure
  action group's webhook sends when "Enable the common alert schema"
  is on. Metric, log search and activity log alerts all arrive in it;
  see :func:`normalize_azure_monitor` for how each field is used.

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
from typing import TYPE_CHECKING, Any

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

# Azure Monitor intake limits. Azure itself caps a common-schema
# alert at 256 KB, so a bigger body is not one Azure sent.
MAX_AZURE_PAYLOAD_BYTES = 256 * 1024
MAX_AZURE_RESOURCE_ID_LENGTH = 1000
MAX_AZURE_RESOURCE_IDS = 50
# How much of an alert's condition is kept as annotations: the
# first few criteria and dimensions, each line length-capped.
MAX_AZURE_CRITERIA_KEPT = 5
MAX_AZURE_DIMENSIONS_KEPT = 10

AZURE_COMMON_SCHEMA_ID = "azureMonitorCommonAlertSchema"
# Azure's five severities and the words the rest of the agent uses.
AZURE_SEVERITIES = {
    "Sev0": "critical",
    "Sev1": "error",
    "Sev2": "warning",
    "Sev3": "info",
    "Sev4": "verbose",
}
AZURE_MONITOR_CONDITIONS = {"Fired": FIRING, "Resolved": RESOLVED}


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
    source: str  # "alertmanager", "generic" or "azure-monitor"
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


def _truncate(text: str, limit: int) -> str:
    """Shorten *text* to at most *limit* characters."""
    return text if len(text) <= limit else text[: limit - 3] + "..."


class AzureEssentials(BaseModel):
    """The ``data.essentials`` block every common-schema alert carries.

    Field names follow Microsoft's documented schema. Fields the
    agent does not use are ignored. The fields it does use are
    bounded: an identifier or list that is too long is refused,
    and the rule's free-text description is shortened, so a real
    alert with a long description is still accepted.
    """

    model_config = {"populate_by_name": True}

    alert_id: str = Field(
        alias="alertId", min_length=1, max_length=MAX_AZURE_RESOURCE_ID_LENGTH
    )
    alert_rule: str = Field(
        alias="alertRule", min_length=1, max_length=MAX_SHORT_TEXT_LENGTH
    )
    severity: str = Field(max_length=MAX_SHORT_TEXT_LENGTH)
    signal_type: str | None = Field(
        default=None, alias="signalType", max_length=MAX_SHORT_TEXT_LENGTH
    )
    monitor_condition: str = Field(
        alias="monitorCondition", max_length=MAX_SHORT_TEXT_LENGTH
    )
    monitoring_service: str | None = Field(
        default=None, alias="monitoringService", max_length=MAX_SHORT_TEXT_LENGTH
    )
    alert_target_ids: list[str] | None = Field(
        default=None, alias="alertTargetIDs", max_length=MAX_AZURE_RESOURCE_IDS
    )
    configuration_items: list[str] | None = Field(
        default=None, alias="configurationItems", max_length=MAX_AZURE_RESOURCE_IDS
    )
    target_resource_type: str | None = Field(
        default=None, alias="targetResourceType", max_length=MAX_SHORT_TEXT_LENGTH
    )
    target_resource_group: str | None = Field(
        default=None, alias="targetResourceGroup", max_length=MAX_SHORT_TEXT_LENGTH
    )
    fired_date_time: datetime | None = Field(default=None, alias="firedDateTime")
    description: str | None = None

    @field_validator("severity")
    @classmethod
    def _known_severity(cls, v: str) -> str:
        if v not in AZURE_SEVERITIES:
            raise ValueError(
                "severity must be one of " + ", ".join(AZURE_SEVERITIES)
            )
        return v

    @field_validator("monitor_condition")
    @classmethod
    def _known_condition(cls, v: str) -> str:
        if v not in AZURE_MONITOR_CONDITIONS:
            raise ValueError("monitorCondition must be Fired or Resolved")
        return v

    @field_validator("alert_target_ids", "configuration_items")
    @classmethod
    def _ids_are_bounded(cls, v: list[str] | None) -> list[str] | None:
        for item in v or []:
            if len(item) > MAX_AZURE_RESOURCE_ID_LENGTH:
                raise ValueError("a resource ID is too long")
        return v

    @field_validator("description")
    @classmethod
    def _description_is_shortened(cls, v: str | None) -> str | None:
        return None if v is None else _truncate(v, MAX_SUMMARY_LENGTH)


class AzureAlertData(BaseModel):
    """The ``data`` block: essentials, the alert context, custom properties."""

    model_config = {"populate_by_name": True}

    essentials: AzureEssentials
    # Its shape depends on the kind of alert (metric, log search,
    # activity log, ...). It is read field by field, defensively, in
    # normalize_azure_monitor; the whole body is already size-capped.
    alert_context: dict[str, Any] | None = Field(default=None, alias="alertContext")
    # Key/value pairs the operator set on the alert rule or action
    # group. They may name the agent's target (see the docs).
    custom_properties: dict[str, str] | None = Field(
        default=None, alias="customProperties"
    )

    @field_validator("custom_properties")
    @classmethod
    def _custom_properties_are_bounded(
        cls, v: dict[str, str] | None
    ) -> dict[str, str] | None:
        return None if v is None else _check_metadata(v)


class AzureMonitorPayload(BaseModel):
    """The webhook body an Azure action group sends in the common schema."""

    model_config = {"populate_by_name": True}

    schema_id: str = Field(alias="schemaId", max_length=MAX_SHORT_TEXT_LENGTH)
    data: AzureAlertData

    @field_validator("schema_id")
    @classmethod
    def _is_common_schema(cls, v: str) -> str:
        if v != AZURE_COMMON_SCHEMA_ID:
            raise ValueError(
                f"schemaId must be {AZURE_COMMON_SCHEMA_ID}: turn on the "
                "common alert schema for this action group's webhook"
            )
        return v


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


def _arm_parts(resource_id: str) -> tuple[str | None, str | None]:
    """Resource group and resource name from an Azure resource ID.

    ``/subscriptions/S/resourceGroups/RG/providers/NS/TYPE/NAME`` gives
    ``("rg", "name")``. Azure names are case-insensitive and its own
    payloads mix cases, so both come back lower-cased; that keeps one
    resource's alerts in one group. Parts that are missing are None.
    """
    parts = [p for p in resource_id.split("/") if p]
    lowered = [p.lower() for p in parts]
    group = None
    if "resourcegroups" in lowered:
        index = lowered.index("resourcegroups")
        if index + 1 < len(parts):
            group = lowered[index + 1]
    name = lowered[-1] if "providers" in lowered and len(parts) > 1 else None
    return group, name


def _context_text(value: object) -> str:
    """One context field as one bounded line of text ('' if absent)."""
    if value is None or isinstance(value, (dict, list)):
        return ""
    return _truncate(_one_line(str(value)), MAX_METADATA_VALUE_LENGTH)


def _criteria_text(criterion: dict[str, Any]) -> str:
    """One ``allOf`` entry as a short line: what was measured, against what."""
    what = _context_text(criterion.get("metricName")) or (
        "log query" if criterion.get("searchQuery") is not None else ""
    ) or _context_text(criterion.get("webTestName")) or "condition"
    parts = [what]
    operator = _context_text(criterion.get("operator"))
    threshold = _context_text(criterion.get("threshold"))
    if operator or threshold:
        parts.append(" ".join(p for p in (operator, threshold) if p))
    value = _context_text(criterion.get("metricValue"))
    if value:
        parts.append(f"(observed {value})")
    return " ".join(parts)


def _azure_context_annotations(context: dict[str, Any] | None) -> dict[str, str]:
    """The parts of ``alertContext`` worth keeping, as bounded text.

    Kept: each condition's metric or query, operator, threshold and
    observed value; the first query text and dimensions (log search
    alerts); the operation, its status, source and level (activity
    log alerts). Left out on purpose: links (they lead off to the
    portal), the caller and the token claims (who did it is personal
    data the diagnosis does not need).
    """
    if not context:
        return {}
    notes: dict[str, str] = {}
    condition_type = _context_text(context.get("conditionType"))
    if condition_type:
        notes["condition_type"] = condition_type
    condition = context.get("condition")
    criteria = condition.get("allOf") if isinstance(condition, dict) else None
    if isinstance(criteria, list):
        kept = [c for c in criteria if isinstance(c, dict)][:MAX_AZURE_CRITERIA_KEPT]
        lines = [_criteria_text(c) for c in kept]
        if lines:
            notes["condition"] = _truncate(
                "; ".join(lines), MAX_METADATA_VALUE_LENGTH
            )
        for criterion in kept:
            query = _context_text(criterion.get("searchQuery"))
            if query:
                notes.setdefault("search_query", query)
            dimensions = criterion.get("dimensions")
            if isinstance(dimensions, list) and "dimensions" not in notes:
                pairs = [
                    f"{_context_text(d.get('name'))}={_context_text(d.get('value'))}"
                    for d in dimensions[:MAX_AZURE_DIMENSIONS_KEPT]
                    if isinstance(d, dict)
                ]
                if pairs:
                    notes["dimensions"] = _truncate(
                        ", ".join(pairs), MAX_METADATA_VALUE_LENGTH
                    )
    for field, key in (
        ("operationName", "operation"),
        ("status", "operation_status"),
        ("eventSource", "event_source"),
        ("level", "level"),
    ):
        text = _context_text(context.get(field))
        if text:
            notes[key] = text
    return notes


def normalize_azure_monitor(
    payload: AzureMonitorPayload, default_environment: str = "demo"
) -> IncomingAlert:
    """Turn one Azure Monitor common-schema alert into one incoming alert.

    How the fields are used, in plain words:

    - **Fingerprint.** Made from ``alertId``. Azure keeps one alert
      ID for an alert from "Fired" to "Resolved", so a repeat is a
      duplicate and the resolve finds its incident.
    - **Name.** ``alertRule``, the alert rule's name.
    - **Target.** ``service``, ``namespace`` and ``environment`` from
      the alert's custom properties when the operator set them;
      otherwise the service is the first target resource's name
      (``alertTargetIDs``) and the namespace its resource group.
      The environment otherwise is the server's default.
    - **Severity.** Sev0 to Sev4 become critical, error, warning,
      info and verbose; the original is kept as ``azure_severity``.
    - **Status.** ``monitorCondition`` "Fired" fires, "Resolved"
      resolves, exactly like an Alertmanager resolved alert.
    - **Title.** The rule's description, or else the rule name and
      its condition (for example "Percentage CPU GreaterThan 25").

    Like every alert, all of it is data: none of it is run or obeyed.
    """
    essentials = payload.data.essentials
    custom = payload.data.custom_properties or {}
    target_ids = essentials.alert_target_ids or []
    group, name = _arm_parts(target_ids[0]) if target_ids else (None, None)
    config_items = essentials.configuration_items or []
    service = _truncate(
        custom.get("service")
        or name
        or (config_items[0].lower() if config_items else "")
        or "unknown",
        MAX_SHORT_TEXT_LENGTH,
    )
    namespace = _truncate(
        custom.get("namespace")
        or (essentials.target_resource_group or "").lower()
        or group
        or "default",
        MAX_SHORT_TEXT_LENGTH,
    )
    environment = custom.get("environment") or default_environment
    severity = AZURE_SEVERITIES[essentials.severity]
    alert_name = essentials.alert_rule

    labels: dict[str, str] = {
        **custom,
        "alertname": alert_name,
        "service": service,
        "namespace": namespace,
        "environment": environment,
        "severity": severity,
        "azure_severity": essentials.severity,
    }
    for key, value in (
        ("signal_type", essentials.signal_type),
        ("monitoring_service", essentials.monitoring_service),
        ("target_resource_type", essentials.target_resource_type),
        ("target_resource_id", target_ids[0] if target_ids else None),
    ):
        if value:
            labels[key] = value

    annotations = _azure_context_annotations(payload.data.alert_context)
    description = _one_line(essentials.description or "")
    if description:
        annotations["description"] = description
    else:
        what = (
            annotations.get("condition")
            or " ".join(
                p
                for p in (
                    annotations.get("operation"),
                    annotations.get("operation_status"),
                )
                if p
            )
        )
        if what:
            annotations["summary"] = _truncate(
                f"{alert_name} on {service}: {what}", MAX_METADATA_VALUE_LENGTH
            )

    return IncomingAlert(
        fingerprint=fingerprint_for_labels({"azure_alert_id": essentials.alert_id}),
        alert_name=alert_name,
        title=_title_for(alert_name, service, annotations),
        target=Target(environment=environment, namespace=namespace, service=service),
        severity=severity,
        status=AZURE_MONITOR_CONDITIONS[essentials.monitor_condition],
        source="azure-monitor",
        labels=labels,
        annotations=annotations,
        starts_at=essentials.fired_date_time,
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

        grouped_incident = self._open_group_incident(alert)
        if grouped_incident is not None:
            if len(grouped_incident.evidence) >= self._max_evidence_per_incident:
                raise IngestionLimitError(
                    f"incident {grouped_incident.id} already holds "
                    f"{self._max_evidence_per_incident} evidence records; "
                    "grouped alert refused"
                )
            grouped_incident.add_evidence(self._evidence_for(alert))
            self._incident_by_fingerprint[alert.fingerprint] = grouped_incident.id
            log.info("alert grouped into incident %s", grouped_incident.id)
            return IngestResult(incident=grouped_incident, grouped=True)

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

    def _open_group_incident(self, alert: IncomingAlert) -> Incident | None:
        """The open incident for this alert's group, if there is one.

        The group index is restored from disk and can drift: an entry
        may point at an incident that is gone, already resolved, or
        for another target. Such an entry is stale — drop it and
        report no open incident, the same guard the fingerprint
        paths already apply, instead of trusting the index blindly
        (finding B1).
        """
        grouped_id = self._active_by_group.get(alert.group_key)
        if grouped_id is None:
            return None
        incident = self._incidents.get(grouped_id)
        if (
            incident is None
            or incident.status is IncidentStatus.RESOLVED
            or incident.target != alert.target
        ):
            del self._active_by_group[alert.group_key]
            log.info(
                "stale group entry for incident %s dropped", grouped_id
            )
            return None
        return incident

    def _resolve(self, alert: IncomingAlert) -> IngestResult:
        group_incident = self._open_group_incident(alert)
        incident_id = group_incident.id if group_incident is not None else None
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
