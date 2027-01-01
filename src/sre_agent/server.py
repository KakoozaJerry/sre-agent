"""Webhook server: the agent's front door for alerts.

Run it with:

    uvicorn sre_agent.server:app --port 8080

Endpoints, in plain words:

- ``GET /health`` — is the agent up? Always answers ``{"status": "ok"}``.
  This one stays open even when a token is set, so a health check
  never needs the secret.
- ``POST /webhooks/alertmanager`` — send an Alertmanager payload;
  each alert in it is ingested (see ingestion.py for dedupe/grouping).
- ``POST /webhooks/generic`` — send one simple alert as JSON.
- ``POST /webhooks/azure-monitor`` — send one Azure Monitor alert in
  the common alert schema (what an Azure action group's webhook sends
  with "Enable the common alert schema" on). The body is capped at
  ``MAX_AZURE_PAYLOAD_BYTES``; a bigger one gets a 413. It takes the
  API token, or the Microsoft Entra ID token an Azure "Secure
  Webhook" action sends (see below and ``azure_auth.py``).
- ``GET /incidents`` — list the incidents the agent knows about.
- ``GET /incidents/{id}`` — one incident, in full.
- ``POST /incidents/{id}/actions`` — propose a runbook fix for a
  diagnosed incident; the policy engine decides and, when it asks
  for a human, the proposal is stored as a pending approval.
- ``GET /incidents/{id}/approvals`` — the pending approvals held
  for one incident, with their state.
- ``POST /incidents/{id}/approvals/{pending_id}/approve`` — one
  authenticated approver approves one pending action; it then
  runs, once.
- ``POST /incidents/{id}/approvals/{pending_id}/reject`` — one
  authenticated approver turns one pending action down; nothing
  runs.

Authentication (security finding F-01, fixed after v0.1.0): set the
``SRE_AGENT_API_TOKEN`` environment variable (or pass ``auth_token``
to :func:`create_app`) and every endpoint except ``/health`` then
requires that exact token in the ``X-SRE-Agent-Token`` header —
webhooks and incident reads alike. A missing or wrong token gets a
401 and nothing is ingested or shown. With no token set, the server
is unauthenticated, exactly as v0.1.0 was: that stays fine for one
operator on their own machine, and only for that. Before the server
is shared with anyone else, set a token. Alertmanager can send the
header too (its webhook receiver's ``http_config``), and the CLI
sends it automatically when the same environment variable is set.
An Azure action group cannot send a custom header, so the Azure
Monitor webhook also accepts the Microsoft Entra ID token an action
group's "Secure Webhook" action sends (``Authorization: Bearer``),
when the server is configured with the tenant and audience to expect
(``azure_entra``, or the ``SRE_AGENT_AZURE_*`` variables; see
``azure_auth.py``). Nothing secret goes in the webhook address. With
Entra ID configured, that webhook refuses a request that carries
neither a good Entra token nor the API token, even when no API token
is set.

Approver authentication (finding S2, fixed after the 2026-11-22
review): approving is a separate credential from the API token.
Each approver has their own token, bound to their name by the
operator (pass ``approver_tokens`` to :func:`create_app`, or set
``SRE_AGENT_APPROVER_TOKENS`` to a JSON object mapping tokens to
names). The approve and reject endpoints require that credential
in the ``X-SRE-Agent-Approver-Token`` header, and the name written
to the audit log is the name bound to the credential presented —
never a name the request merely claims, so the API token alone
cannot approve anything and an approval cannot be recorded under
someone else's name. With no approver credentials configured, the
approve and reject endpoints refuse: approvals are disabled until
an operator configures who may approve.

Diagnosis (Phase 7): when the app is built with a tool layer
(``create_app(tool_layer=...)``), the reasoning loop runs inside
the server. A firing alert that opens a new incident is diagnosed
at once: the loop's evidence, its possible causes and its
diagnosis are stored on the incident itself, so ``GET
/incidents/{id}`` — and the CLI's ``show`` command, which reads
that endpoint — show the diagnosis with the incident. An update
that groups onto an incident a human was handed (status
"escalated") is diagnosed again; a duplicate changes nothing and
is never re-diagnosed, and an incident already diagnosed keeps
its diagnosis when a grouped alert adds evidence. The shipped
``app`` is built with the demo tool layer, so its diagnoses come
from the seeded demo data and claim nothing about a real system;
an app built with no tool layer records incidents only, exactly
as before. If the loop itself fails, the incident stays as
ingestion left it and the failure is logged — a broken diagnosis
never loses an alert.

Adapter evidence (Phase 7): when the app is also built with a
bundle of read adapters (``create_app(adapters=...)``, see
``adapters.AdapterSources``), the loop asks each selected
adapter one fixed question during a diagnosis and stores the
answers on the incident as evidence, under the same rules as
in ``reasoning.py``: adapter questions are built only from
validated target names, a failing adapter is skipped, and
adapter answers can support a claim or a cause only as counts
and measured values. The shipped ``app`` is built with the demo
adapter bundle, so its diagnoses carry Kubernetes, Datadog and
Azure Monitor evidence from the same seeded demo picture; a
real deployment passes its own bundle, whose live adapters
already passed the backend address rules when they were built.
An app built with adapters but no tool layer still records
only, because adapters supplement the loop, they do not
replace it.

Memory advice (Phase 7): when the app is also built with a
memory of past incidents (``create_app(memory=...)``, see
``memory.IncidentMemory``), the loop attaches that memory's
report to each incident it diagnoses — similar past incidents,
each runbook's record, and suggested runbooks — stored on the
incident as ``memory_report``, so ``GET /incidents/{id}`` and
``sre-agent show`` carry it with the diagnosis. The report is
computed after the diagnosis is decided and is advice only:
it is never an input to a claim, a cause, a proposal or an
action, and the server creates no proposal from a suggestion —
a suggested fix still has to be proposed and approved through
the live approval flow like any other. The shipped ``app`` is
built with the seeded demo memory (four past incidents), so
its diagnosed demo incidents carry advice from that seeded
past and claim nothing about a real system; an app built with
no memory attaches none, and a memory handed in without a
tool layer still records only, because there is no diagnosis
to attach advice to.

Database store (Phase 7): the store is passed in, so a server
built with ``storage.SQLiteIncidentStore`` (a file path) keeps
its incidents across a restart — diagnoses included, because a
diagnosis is a field on the incident — and its pending approvals
too: the server restores the approvals the store holds when it
starts, keeps each new one through the store, and saves the
incident again after a diagnosis and after a run, which is what
writes those later changes through. A restored approval keeps
its original expiry, and a decided one stays decided. A server
built with the in-memory store (the shipped ``app`` included)
behaves exactly as before: stop it and its incidents and
approvals are gone.

Live approvals (Phase 7): when the app is built with an
environment policy and a runbook backend
(``create_app(approval_policy=..., runbook_backend=...)``), the
server also serves the Tier 2 approval flow. A fix is proposed
for one diagnosed incident: the proposal's target is the target
pinned on that incident — the request body cannot name a target,
so a proposal cannot be aimed anywhere else — and how many
replicas it touches is counted from the backend's real state by
``runbooks.build_action``, never claimed by the proposer. The
policy engine decides, and the decision is written to the
server's audit log before anything else happens. A denied
proposal is refused. A proposal the policy sends for approval
waits as a pending action for at most 15 minutes; approving it
re-runs the policy check at approval time (a halt or tightening
since the proposal stands), spends the approval before the run
starts, and runs the fix exactly once. Rejecting a pending
action runs nothing. A run that succeeds adds its result to the
incident as evidence and moves the incident to "mitigating" —
never straight to "resolved", because the server has not checked
that the fix worked; resolution still arrives as a resolved
alert, as it always has. The shipped ``app`` is built with the
demo policy (Tier 2, the demo environment) and the demo runbook
backend, so its approvals act on the seeded demo workloads only
and claim nothing about a real system; an app built without a
policy or a backend holds no approvals, and its approval routes
answer 409 saying so.

Hosted demo mode (Phase 10): a server built with
``tier3_only=True`` can run only what its policy allows outright.
A proposal the policy sends for a human's approval is refused
with 403 and no pending action is created, and the approve and
reject routes answer 409 — in that mode there is no approval
path at all, so the only actions that can ever run are the ones
a Tier 3 grant pre-approved. ``hosted_demo.py`` builds the
public-safe server this way: a token is required, the data is
the seeded demo data only, and the policy is the demo Tier 3
grant. See ``docs/hosted-demo.md``.
"""

from __future__ import annotations

import json
import os
import queue
import secrets
import threading
from datetime import UTC, datetime, timedelta

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field, ValidationError

from . import approvals as approvals_module
from .adapters import AdapterSources, demo_adapter_sources
from .approvals import (
    ApprovalDenied,
    ApprovalError,
    PendingAction,
    approve_pending,
    execute_approved,
    route_proposal,
)
from .audit import AuditLog, parameters_hash, verify_audit_file
from .azure_auth import (
    EntraConfig,
    EntraKeysUnavailable,
    EntraTokenError,
    EntraTokenVerifier,
    bearer_token,
    entra_config_from_env,
)
from .ingestion import (
    MAX_AZURE_PAYLOAD_BYTES,
    AlertmanagerPayload,
    AzureMonitorPayload,
    GenericAlertPayload,
    IncidentStore,
    IngestionLimitError,
    IngestResult,
    normalize_alertmanager,
    normalize_azure_monitor,
    normalize_generic,
)
from .logging_config import get_logger
from .memory import IncidentMemory, demo_incident_memory
from .metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from .metrics import AgentMetrics
from .model_backend import DiagnosisBackend
from .models import Incident, IncidentStatus
from .policy import (
    Decision,
    EnvironmentPolicy,
    PolicyResult,
    Tier,
    classify_action,
)
from .reasoning import ReasoningLoop
from .runbooks import (
    RunbookError,
    RunbookExecutor,
    WorkloadBackend,
    build_action,
    demo_runbooks,
)
from .tier3 import demo_tier2_policy
from .tools import ToolLayer, demo_tool_layer

log = get_logger(__name__)

ENV_API_TOKEN = "SRE_AGENT_API_TOKEN"
TOKEN_HEADER = "X-SRE-Agent-Token"
ENV_APPROVER_TOKENS = "SRE_AGENT_APPROVER_TOKENS"
ENV_BACKGROUND_DIAGNOSIS = "SRE_AGENT_BACKGROUND_DIAGNOSIS"
# Diagnoses waiting for the background worker, at most. Past this a
# diagnosis runs inside the request, as it does with no worker, so
# a flood of alerts slows the sender down instead of growing memory.
DIAGNOSIS_QUEUE_LIMIT = 1000
APPROVER_TOKEN_HEADER = "X-SRE-Agent-Approver-Token"


async def _bounded_body(request: Request) -> bytes:
    """Read the request body, refusing anything over the Azure cap.

    The declared length is checked first, then the bytes actually
    read, so a sender that lies about (or omits) Content-Length is
    still stopped at the cap without the server holding more.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            too_big = int(declared) > MAX_AZURE_PAYLOAD_BYTES
        except ValueError:
            raise HTTPException(
                status_code=400, detail="bad Content-Length header"
            ) from None
        if too_big:
            raise HTTPException(
                status_code=413,
                detail=f"body is over {MAX_AZURE_PAYLOAD_BYTES} bytes",
            )
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > MAX_AZURE_PAYLOAD_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"body is over {MAX_AZURE_PAYLOAD_BYTES} bytes",
            )
    return bytes(received)


def _azure_payload(body: bytes) -> AzureMonitorPayload:
    """Parse a size-checked body as one common-schema alert, or answer 422.

    The error names what is wrong and where, without echoing the
    sender's input back.
    """
    try:
        raw = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=422, detail="body is not valid JSON") from exc
    try:
        return AzureMonitorPayload.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=[
                {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
                for err in exc.errors()
            ],
        ) from exc


def _result_view(result: IngestResult) -> dict[str, object]:
    incident = result.incident
    return {
        "incident_id": incident.id if incident else None,
        "created": result.created,
        "duplicate": result.duplicate,
        "grouped": result.grouped,
        "resolved": result.resolved,
        "instance_recovered": result.instance_recovered,
        "status": incident.status.value if incident else None,
        "diagnosis": incident.diagnosis if incident else None,
    }


def _incident_summary(store: IncidentStore, incident: Incident) -> dict[str, object]:
    return {
        "id": incident.id,
        "title": incident.title,
        "status": incident.status.value,
        "target": incident.target.model_dump(),
        "evidence_count": len(incident.evidence),
        "duplicate_count": store.duplicate_count(incident.id),
        "diagnosis": incident.diagnosis,
        "memory_matches": (
            len(incident.memory_report.matches) if incident.memory_report else 0
        ),
        "memory_suggestions": (
            len(incident.memory_report.suggestions)
            if incident.memory_report
            else 0
        ),
    }


class ProposeActionRequest(BaseModel):
    """One fix proposed through the server, for one incident.

    There is deliberately no target field: the action's target is
    the target pinned on the incident named in the URL, so a
    request cannot aim a fix anywhere else.
    """

    runbook_id: str = Field(max_length=200)
    parameters: dict[str, str | int | float | bool] = Field(default_factory=dict)
    rationale: str = Field(
        default="proposed through the server for this incident",
        max_length=1000,
    )


class ApprovalDecisionRequest(BaseModel):
    """A decision on one pending action, as the API accepts it.

    There is deliberately no name field: who decided is taken from
    the approver credential presented with the call (see
    ``APPROVER_TOKEN_HEADER``), never from anything the request
    claims. A body sent by an older client, name included, is
    accepted and its claimed name ignored.
    """


# How long a pending action and its decision stay in a running
# server's memory after its approval window closes (ROADMAP M1.6).
APPROVAL_RETENTION = timedelta(hours=1)


def _check_audit_chain(audit: AuditLog) -> str:
    """Check a file-backed audit log's hash chain once, at start-up.

    Returns "intact", "broken" or "not_checked" (an in-memory log or
    a file not written yet). Every problem found is logged as an
    error, never hidden (ROADMAP M3.4).
    """
    path = audit.path
    if path is None or not path.exists():
        return "not_checked"
    problems = verify_audit_file(path)
    if not problems:
        log.info("audit log %s: hash chain intact", path)
        return "intact"
    for problem in problems[:20]:
        log.error("audit log %s: %s", path, problem)
    log.error(
        "audit log %s: hash chain BROKEN (%d problem(s)); the file may have "
        "been edited; new records still chain from its last record",
        path,
        len(problems),
    )
    return "broken"


class _PerIncidentLocks:
    """One lock per incident id, made on first use and dropped on resolve."""

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()

    def get(self, incident_id: str) -> threading.Lock:
        with self._guard:
            lock = self._locks.get(incident_id)
            if lock is None:
                lock = self._locks[incident_id] = threading.Lock()
            return lock

    def drop(self, incident_id: str) -> None:
        with self._guard:
            self._locks.pop(incident_id, None)

    def __len__(self) -> int:
        with self._guard:
            return len(self._locks)

    def __contains__(self, incident_id: object) -> bool:
        with self._guard:
            return incident_id in self._locks


def _pending_view(
    pending: PendingAction, decisions: dict[str, str]
) -> dict[str, object]:
    """One pending action as the API shows it, with its state."""
    if pending.id in decisions:
        status = decisions[pending.id]
    elif pending.is_expired(approvals_module._utcnow()):
        status = "expired"
    else:
        status = "pending"
    return {
        "id": pending.id,
        "incident_id": pending.incident_id,
        "runbook_id": pending.action.runbook_id,
        "target": pending.action.target.model_dump(),
        "parameters": pending.action.parameters,
        "replicas_affected": pending.action.replicas_affected,
        "parameters_hash": pending.parameters_hash,
        "reason": pending.reason,
        "status": status,
        "created_at": pending.created_at.isoformat(),
        "expires_at": pending.expires_at.isoformat(),
    }


def create_app(
    store: IncidentStore | None = None,
    auth_token: str | None = None,
    approver_tokens: dict[str, str] | None = None,
    tool_layer: ToolLayer | None = None,
    approval_policy: EnvironmentPolicy | None = None,
    runbook_backend: WorkloadBackend | None = None,
    audit_log: AuditLog | None = None,
    adapters: AdapterSources | None = None,
    memory: IncidentMemory | None = None,
    diagnosis_backend: DiagnosisBackend | None = None,
    tier3_only: bool = False,
    background_diagnosis: bool | None = None,
    azure_entra: EntraConfig | EntraTokenVerifier | None = None,
) -> FastAPI:
    """Build the webhook app. Pass a store to share or inspect state.

    ``auth_token`` wins when given; otherwise the token is read from
    the ``SRE_AGENT_API_TOKEN`` environment variable. An empty value
    counts as no token.

    ``approver_tokens`` maps each approver's own credential to the
    name recorded for them in the audit log; it wins when given,
    otherwise the map is read from the ``SRE_AGENT_APPROVER_TOKENS``
    environment variable as a JSON object. The approve and reject
    endpoints require one of these credentials, separate from the
    API token, and record the name bound to it. With no approver
    credentials configured, those endpoints refuse and approvals
    are disabled.

    ``tool_layer`` turns on server-side diagnosis: with one given,
    the reasoning loop diagnoses each new incident as its alert is
    ingested, and the diagnosis is stored on the incident. With no
    tool layer, the server records incidents only.

    ``approval_policy`` and ``runbook_backend`` together turn on
    live approvals: proposals for diagnosed incidents are decided
    by that policy (every decision written to ``audit_log``, a
    fresh in-memory one when none is given) and approved actions
    run against that backend. With either missing, the server
    holds no approvals and the approval routes answer 409.

    ``adapters`` selects read adapters as extra evidence sources
    for the loop's diagnoses. It only takes effect together with
    a ``tool_layer``: with no tool layer there is no loop, and
    the server records incidents only.

    ``memory`` hands the loop a memory of past incidents; the
    loop attaches its advice (a ``MemoryReport``) to each
    incident it diagnoses, after the diagnosis is decided. It
    likewise only takes effect together with a ``tool_layer``.

    ``diagnosis_backend`` selects who reads the gathered
    evidence for the loop's diagnoses (see
    ``model_backend.py``). With none given, the deterministic
    backend runs — the default. A language-model backend takes
    effect only when an operator builds one and passes it here
    on purpose; the shipped ``app`` below passes none, so the
    model backend is off in the shipped server. It likewise
    only takes effect together with a ``tool_layer``.

    ``store`` may be a ``storage.SQLiteIncidentStore``: then
    incidents, diagnoses and pending approvals persist in its
    file and are restored when a server is built on it again.
    With the in-memory store (the default) nothing persists.

    A ``runbook_backend`` that says ``tier2_only`` (the Kubernetes
    backend, ROADMAP M4.4) is refused at start-up together with a
    policy that pre-approves anything or with ``tier3_only``.

    ``tier3_only`` turns off the approval path: a proposal the
    policy does not allow outright is refused and never becomes
    a pending action, and the approve/reject routes answer 409.
    Only a policy ALLOW — in the hosted demo, the demo Tier 3
    grant — can run an action on such a server.

    ``background_diagnosis`` runs each diagnosis on one worker
    thread instead of inside the webhook request (ROADMAP M3.3), so
    a slow diagnosis backend cannot make Alertmanager time out and
    send the same alerts again. The webhook then answers as soon as
    the alert is ingested, with the incident still in triage; read
    the incident later for its diagnosis. Off unless asked for:
    ``True``, or with ``None`` (the default) the
    ``SRE_AGENT_BACKGROUND_DIAGNOSIS`` environment variable set to
    ``1``, ``true`` or ``yes``.

    ``GET /metrics`` (behind the API token like every route but the
    probes) shows the agent's own counters in the Prometheus text
    format (see ``metrics.py``). ``GET /ready`` and ``GET /health``
    need no token and show no incident data. At start-up a
    file-backed audit log's hash chain is checked; a broken chain is
    logged as an error and reported by ``/ready``, never hidden
    (ROADMAP M3.4).

    ``azure_entra`` makes ``POST /webhooks/azure-monitor`` accept the
    Microsoft Entra ID token an Azure "Secure Webhook" action sends
    (see ``azure_auth.py``): pass the settings (``EntraConfig``) or a
    ready verifier. With ``None`` the settings are read from the
    ``SRE_AGENT_AZURE_TENANT_ID`` and ``SRE_AGENT_AZURE_AUDIENCES``
    variables (plus the optional cloud, role and caller variables);
    with those unset, that webhook takes the API token like the
    others. Half a configuration, or Entra ID settings without the
    ``azure`` extra installed, stops the app from being built.
    """
    if runbook_backend is not None and getattr(runbook_backend, "tier2_only", False):
        # A backend that changes real workloads (ROADMAP M4.4) runs
        # only what a named human approved: no Tier 3 grant, no
        # tier3_only mode.
        if tier3_only:
            raise ValueError(
                "this runbook backend is Tier 2 only; it cannot be used "
                "with tier3_only=True"
            )
        if approval_policy is not None and (
            approval_policy.granted_tier >= Tier.ACT_WITHIN_BOUNDS
            or approval_policy.tier3_runbooks
        ):
            raise ValueError(
                "this runbook backend is Tier 2 only; its approval policy "
                "must not pre-approve any runbook (no Tier 3 grant)"
            )
    incident_store = store if store is not None else IncidentStore()
    metrics = AgentMetrics()
    if background_diagnosis is None:
        background_diagnosis = os.environ.get(ENV_BACKGROUND_DIAGNOSIS, "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
    loop = (
        ReasoningLoop(
            tool_layer, adapters=adapters, memory=memory, backend=diagnosis_backend
        )
        if tool_layer is not None
        else None
    )
    executor = (
        RunbookExecutor(runbook_backend) if runbook_backend is not None else None
    )
    audit = audit_log if audit_log is not None else AuditLog()
    audit_chain = _check_audit_chain(audit)
    # Restored approvals (a database store hands back what a
    # previous server left; the in-memory store hands back none).
    pendings, decisions = incident_store.load_approvals()
    # Guards the check-then-decide step of approve and reject, so two
    # concurrent requests (a double click, a client retry, an approve
    # racing a reject) cannot both decide the same pending action.
    decision_lock = threading.Lock()
    # Guards every path that runs a fix for one incident, from its
    # DIAGNOSED check through the transition its run makes: a Tier 3
    # proposal and an approval alike. Two concurrent proposals (a
    # double click on the hosted demo), two approvals of different
    # pending fixes for one incident, or a Tier 3 proposal racing an
    # approval cannot both pass the check and both run an action
    # against one incident. One lock per incident (ROADMAP M1.3), so
    # a slow fix on one incident does not hold up every other one;
    # the runbook executor serialises runs on the shared workloads
    # itself. Always taken before decision_lock, never after.
    action_locks = _PerIncidentLocks()
    # One lock per incident around its diagnosis. Two alerts that
    # group into one incident (two pods firing the same alert) reach
    # diagnose_if_needed concurrently; without this both would see
    # TRIAGING and both run the reasoning loop on one record
    # (duplicate evidence, a second paid model call, and an illegal
    # DIAGNOSED -> DIAGNOSED move), or both would try the
    # ESCALATED -> TRIAGING move and the second would answer 500.
    diagnose_locks = _PerIncidentLocks()

    def _forget_resolved(result: IngestResult) -> None:
        """Drop a resolved incident's locks (ROADMAP M1.6).

        Nothing waits on them any more: a resolved incident is never
        diagnosed again, and a fix needs a diagnosed incident.
        """
        if result.resolved and result.incident is not None:
            diagnose_locks.drop(result.incident.id)
            action_locks.drop(result.incident.id)

    def _prune_approvals() -> None:
        """Forget pending actions long past their window (ROADMAP M1.6).

        A pending action and its decision stay visible for
        ``APPROVAL_RETENTION`` after the approval window closes, so a
        late double click still gets "already decided" or "expired",
        then both are dropped from memory. A database store keeps its
        own rows; this bounds only the running server's memory.
        """
        cutoff = approvals_module._utcnow() - APPROVAL_RETENTION
        with decision_lock:
            stale = [pid for pid, held in pendings.items() if held.expires_at < cutoff]
            for pid in stale:
                del pendings[pid]
                decisions.pop(pid, None)

    def _diagnose_now(incident: Incident) -> None:
        """Run the reasoning loop for one incident that needs it."""
        assert loop is not None
        with diagnose_locks.get(incident.id):
            if incident.status is IncidentStatus.ESCALATED:
                incident.transition(IncidentStatus.TRIAGING)
            if incident.status is not IncidentStatus.TRIAGING:
                return
            try:
                loop.diagnose(incident)
            except Exception:
                log.exception(
                    "diagnosis failed for incident %s; the incident is "
                    "kept as ingested",
                    incident.id,
                )
                outcome = "failed"
            else:
                outcome = (
                    "escalated"
                    if incident.status is IncidentStatus.ESCALATED
                    else "diagnosed"
                )
            metrics.diagnosis(
                outcome,
                (datetime.now(UTC) - incident.created_at).total_seconds(),
            )
            # The diagnosis (or the triage move that preceded a failed
            # one) changed the record outside ingestion: keep the
            # change through the store, so a database store writes it.
            incident_store.save(incident)

    diagnosis_queue: queue.Queue[Incident] = queue.Queue(maxsize=DIAGNOSIS_QUEUE_LIMIT)
    worker_state: dict[str, threading.Thread] = {}
    worker_guard = threading.Lock()

    def _worker() -> None:
        while True:
            incident = diagnosis_queue.get()
            try:
                _diagnose_now(incident)
            except Exception:  # pragma: no cover - _diagnose_now logs its own
                log.exception("background diagnosis worker error")
            finally:
                diagnosis_queue.task_done()

    def _ensure_worker() -> None:
        with worker_guard:
            thread = worker_state.get("worker")
            if thread is None or not thread.is_alive():
                thread = threading.Thread(
                    target=_worker, name="sre-agent-diagnosis", daemon=True
                )
                thread.start()
                worker_state["worker"] = thread

    def diagnose_if_needed(result: IngestResult) -> None:
        """Run the reasoning loop for one ingested alert, if it fits.

        Only two moments are diagnosed: a newly opened incident
        (still in triage), and a grouped update to an incident that
        was escalated to a human (sent back to triage for a fresh
        look). Duplicates, resolved alerts, and incidents already
        diagnosed or further along keep the record they have. With
        background diagnosis on, the incident is queued for the
        worker and this returns at once.
        """
        if loop is None or result.incident is None:
            return
        if result.duplicate or result.resolved or result.instance_recovered:
            return
        incident = result.incident
        if background_diagnosis:
            _ensure_worker()
            try:
                diagnosis_queue.put_nowait(incident)
                return
            except queue.Full:
                log.warning(
                    "diagnosis queue is full (%d); diagnosing incident %s "
                    "inside the request",
                    DIAGNOSIS_QUEUE_LIMIT,
                    incident.id,
                )
        _diagnose_now(incident)

    def _count_alert(result: IngestResult) -> None:
        if result.incident is None:
            metrics.alert("nothing_to_close")
        elif result.created:
            metrics.alert("created")
        elif result.duplicate:
            metrics.alert("duplicate")
        elif result.grouped:
            metrics.alert("grouped")
        elif result.resolved:
            metrics.alert("resolved")
        elif result.instance_recovered:
            metrics.alert("instance_recovered")

    token = auth_token
    if token is None:
        token = os.environ.get(ENV_API_TOKEN) or None
    if token == "":
        token = None
    approvers: dict[str, str] = dict(approver_tokens) if approver_tokens else {}
    if not approvers:
        raw_approvers = os.environ.get(ENV_APPROVER_TOKENS)
        if raw_approvers:
            try:
                parsed = json.loads(raw_approvers)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"{ENV_APPROVER_TOKENS} must be a JSON object mapping "
                    "approver tokens to approver names"
                ) from exc
            if not isinstance(parsed, dict) or not all(
                isinstance(k, str) and isinstance(v, str)
                for k, v in parsed.items()
            ):
                raise ValueError(
                    f"{ENV_APPROVER_TOKENS} must be a JSON object mapping "
                    "approver tokens to approver names"
                )
            approvers = parsed
    for approver_token, approver_name in approvers.items():
        if not approver_token or not approver_name.strip():
            raise ValueError(
                "approver tokens must map a non-empty token to a "
                "non-empty approver name"
            )
        if token is not None and secrets.compare_digest(
            approver_token.encode("utf-8"), token.encode("utf-8")
        ):
            # Otherwise anyone holding the shared API token could
            # approve, and the audit log would name that approver.
            raise ValueError(
                "an approver token must differ from the API token: "
                "the API token must not be able to approve"
            )
    app = FastAPI(title="sre-agent")
    # Read-only handles for tests and operators: how many per-incident
    # locks and pending actions the server is holding (ROADMAP M1.6).
    app.state.diagnose_locks = diagnose_locks
    app.state.action_locks = action_locks
    app.state.pendings = pendings
    app.state.metrics = metrics
    app.state.diagnosis_queue = diagnosis_queue

    def require_token(
        x_sre_agent_token: str | None = Header(default=None, alias=TOKEN_HEADER),
    ) -> None:
        if token is None:
            return
        if x_sre_agent_token is None or not secrets.compare_digest(
            x_sre_agent_token.encode("utf-8"), token.encode("utf-8")
        ):
            raise HTTPException(
                status_code=401, detail="missing or wrong API token"
            )

    guarded = [Depends(require_token)]

    entra_verifier: EntraTokenVerifier | None
    if isinstance(azure_entra, EntraTokenVerifier):
        entra_verifier = azure_entra
    else:
        entra_settings = (
            azure_entra if azure_entra is not None else entra_config_from_env()
        )
        entra_verifier = (
            EntraTokenVerifier(entra_settings) if entra_settings is not None else None
        )

    def require_azure_caller(
        x_sre_agent_token: str | None = Header(default=None, alias=TOKEN_HEADER),
        authorization: str | None = Header(default=None),
    ) -> None:
        """Let in an Azure action group's Entra ID token, or the API token.

        With no Entra ID settings this is the ordinary token check.
        With them, a good Entra ID token from the configured tenant
        (``Authorization: Bearer``) is enough, and so is the API token
        in its usual header; a request with neither is refused, even
        on a server with no API token. Every refusal is a 401 that
        says only that the credential was refused; the reason is
        logged without the token.
        """
        if entra_verifier is None:
            require_token(x_sre_agent_token)
            return
        if (
            token is not None
            and x_sre_agent_token is not None
            and secrets.compare_digest(
                x_sre_agent_token.encode("utf-8"), token.encode("utf-8")
            )
        ):
            return
        bearer = bearer_token(authorization)
        if bearer is None:
            raise HTTPException(
                status_code=401, detail="missing Microsoft Entra ID token"
            )
        try:
            entra_verifier.verify(bearer)
        except EntraKeysUnavailable as exc:
            log.warning("Azure webhook token not checked: %s", exc)
            raise HTTPException(
                status_code=503,
                detail="could not check the token now; try again later",
            ) from exc
        except EntraTokenError as exc:
            log.warning("Azure webhook token refused: %s", exc)
            raise HTTPException(
                status_code=401, detail="Microsoft Entra ID token refused"
            ) from exc

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict[str, object]:
        """Whether this server can take alerts, and its audit chain.

        No token and no incident data: a probe reads it. A broken
        audit chain is reported here (and was logged at start-up)
        but does not make the server unready, because refusing
        alerts would not repair the file and would hide the
        incidents it still records.
        """
        worker = worker_state.get("worker")
        return {
            "status": "ready",
            "audit_chain": audit_chain,
            "diagnosis": (
                "off" if loop is None
                else "background" if background_diagnosis
                else "in request"
            ),
            "diagnosis_queue": diagnosis_queue.qsize(),
            "diagnosis_worker_alive": bool(worker and worker.is_alive()),
        }

    @app.get("/metrics", dependencies=guarded, response_class=PlainTextResponse)
    def metrics_view() -> PlainTextResponse:
        return PlainTextResponse(
            metrics.render(incident_store.list_incidents(), audit.decision_counts()),
            media_type=METRICS_CONTENT_TYPE,
        )

    @app.post("/webhooks/alertmanager", dependencies=guarded)
    def alertmanager_webhook(payload: AlertmanagerPayload) -> dict[str, object]:
        # Each alert is counted, diagnosed and cleaned up as it is
        # ingested, not after the whole payload. If a later alert
        # hits an intake limit, the earlier ones are already fully
        # handled instead of sitting in triaging while Alertmanager
        # retries the batch (finding B3, 22 November 2026 review).
        results = []
        try:
            for alert in normalize_alertmanager(payload):
                result = incident_store.ingest(alert)
                results.append(result)
                _count_alert(result)
                diagnose_if_needed(result)
                _forget_resolved(result)
        except IngestionLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        return {
            "received": len(results),
            "results": [_result_view(r) for r in results],
            "active_incidents": sum(
                1
                for inc in incident_store.list_incidents()
                if inc.status.value != "resolved"
            ),
        }

    @app.post("/webhooks/generic", dependencies=guarded)
    def generic_webhook(payload: GenericAlertPayload) -> dict[str, object]:
        try:
            result = incident_store.ingest(normalize_generic(payload))
        except IngestionLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        _count_alert(result)
        diagnose_if_needed(result)
        _forget_resolved(result)
        return _result_view(result)

    @app.post(
        "/webhooks/azure-monitor", dependencies=[Depends(require_azure_caller)]
    )
    def azure_monitor_webhook(
        body: bytes = Depends(_bounded_body),
    ) -> dict[str, object]:
        payload = _azure_payload(body)
        try:
            result = incident_store.ingest(normalize_azure_monitor(payload))
        except IngestionLimitError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        _count_alert(result)
        diagnose_if_needed(result)
        _forget_resolved(result)
        return _result_view(result)

    @app.get("/incidents", dependencies=guarded)
    def list_incidents() -> list[dict[str, object]]:
        return [
            _incident_summary(incident_store, inc)
            for inc in incident_store.list_incidents()
        ]

    @app.get("/incidents/{incident_id}", dependencies=guarded)
    def get_incident(incident_id: str) -> dict[str, object]:
        incident = incident_store.get(incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        return {
            **incident.model_dump(mode="json"),
            "duplicate_count": incident_store.duplicate_count(incident.id),
        }

    def _incident_or_404(incident_id: str) -> Incident:
        incident = incident_store.get(incident_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        return incident

    def _approvals_or_409() -> tuple[EnvironmentPolicy, RunbookExecutor]:
        if approval_policy is None or executor is None or runbook_backend is None:
            raise HTTPException(
                status_code=409,
                detail="live approvals are not configured on this server",
            )
        return approval_policy, executor

    def _authenticated_approver(presented: str | None) -> str:
        """The name bound to the approver credential on this call.

        The approve and reject endpoints are decided by this name
        and no other: the API token cannot approve, a name claimed
        in a request body is ignored, and with no approver
        credentials configured there is no one who may approve, so
        the endpoints refuse.
        """
        if not approvers:
            raise HTTPException(
                status_code=403,
                detail=(
                    "approvals are disabled on this server: no approver "
                    "credentials are configured (pass approver_tokens "
                    f"or set {ENV_APPROVER_TOKENS})"
                ),
            )
        if presented is not None:
            # Compare as bytes (a str compare_digest raises TypeError on
            # non-ASCII input, which would surface as a 500) and check
            # every token, so timing does not reveal which one matched.
            presented_bytes = presented.encode("utf-8")
            matched: str | None = None
            for approver_token, approver_name in approvers.items():
                if secrets.compare_digest(
                    presented_bytes, approver_token.encode("utf-8")
                ):
                    matched = approver_name
            if matched is not None:
                return matched
        raise HTTPException(
            status_code=401, detail="missing or wrong approver token"
        )

    def _pending_or_404(incident_id: str, pending_id: str) -> PendingAction:
        pending = pendings.get(pending_id)
        if pending is None or pending.incident_id != incident_id:
            raise HTTPException(status_code=404, detail="approval not found")
        return pending

    @app.post(
        "/incidents/{incident_id}/actions",
        dependencies=guarded,
        status_code=201,
    )
    def propose_action(
        incident_id: str, body: ProposeActionRequest
    ) -> dict[str, object]:
        incident = _incident_or_404(incident_id)
        policy, executor = _approvals_or_409()
        assert runbook_backend is not None  # checked by _approvals_or_409
        _prune_approvals()
        with action_locks.get(incident.id):
            if incident.status is not IncidentStatus.DIAGNOSED:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"incident is '{incident.status.value}'; only a diagnosed "
                        "incident can have a fix proposed for it"
                    ),
                )
            try:
                action = build_action(
                    body.runbook_id,
                    incident.target,
                    body.parameters,
                    runbook_backend,
                    rationale=body.rationale,
                )
            except RunbookError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            # The one proposal path (approvals.route_proposal):
            # policy decides, the decision is audited, an outright
            # allow runs, and a fix that needs a human becomes a
            # pending approval. This route keeps only the HTTP
            # mapping and the post-run bookkeeping.
            def _held_pending() -> PendingAction | None:
                # One live pending per incident, runbook and
                # parameters: proposing the same fix again (a
                # retry, a double click) returns the approval
                # already waiting, so two approvals can never run
                # the same action twice. A different runbook or
                # different parameters is a different fix.
                moment = approvals_module._utcnow()
                return next(
                    (
                        held
                        for held in pendings.values()
                        if held.incident_id == incident.id
                        and held.action.runbook_id == action.runbook_id
                        and held.parameters_hash == parameters_hash(action)
                        and held.id not in decisions
                        and not held.is_expired(moment)
                    ),
                    None,
                )

            try:
                routed = route_proposal(
                    action,
                    policy=policy,
                    audit_log=audit,
                    incident_id=incident.id,
                    incident_target=incident.target,
                    executor=executor,
                    pendings_allowed=not tier3_only,
                    reuse_pending=_held_pending,
                )
            except RunbookError as exc:
                raise HTTPException(status_code=422, detail=str(exc)) from exc
            result = routed.result
            if result.decision is Decision.DENY:
                raise HTTPException(status_code=403, detail=result.reason)
            if result.decision is Decision.ALLOW:
                assert routed.run_result is not None
                incident.add_evidence(routed.run_result.to_evidence())
                incident.transition(IncidentStatus.MITIGATING)
                incident_store.save(incident)
                return {
                    "decision": result.decision.value,
                    "reason": result.reason,
                    "summary": routed.run_result.summary,
                    "incident_status": incident.status.value,
                    "pending": None,
                }
            if tier3_only:
                # Hosted demo mode: there is no approval path, so a
                # proposal that is not allowed outright cannot run.
                # The decision is already in the audit log; nothing
                # became pending and nothing ran.
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "this server runs only actions its policy allows "
                        "outright (the Tier 3 demo grant); "
                        f"{body.runbook_id} needs a human approval, and "
                        "approvals are disabled in hosted demo mode"
                    ),
                )
            pending = routed.pending
            assert pending is not None
            if routed.pending_created:
                pendings[pending.id] = pending
                incident_store.save_approval(pending, None)
            return {
                "decision": result.decision.value,
                "reason": result.reason,
                "summary": None,
                "incident_status": incident.status.value,
                "pending": _pending_view(pending, decisions),
            }

    @app.get("/incidents/{incident_id}/approvals", dependencies=guarded)
    def list_approvals(incident_id: str) -> list[dict[str, object]]:
        _incident_or_404(incident_id)
        _approvals_or_409()
        _prune_approvals()
        return [
            _pending_view(pending, decisions)
            for pending in pendings.values()
            if pending.incident_id == incident_id
        ]

    @app.post(
        "/incidents/{incident_id}/approvals/{pending_id}/approve",
        dependencies=guarded,
    )
    def approve_action(
        incident_id: str,
        pending_id: str,
        body: ApprovalDecisionRequest | None = None,
        x_sre_agent_approver_token: str | None = Header(
            default=None, alias=APPROVER_TOKEN_HEADER
        ),
    ) -> dict[str, object]:
        try:
            answer = _approve(incident_id, pending_id, x_sre_agent_approver_token)
        except HTTPException as exc:
            if exc.status_code in (403, 409, 422):
                metrics.approval("refused")
            raise
        metrics.approval("approved")
        return answer

    def _approve(
        incident_id: str,
        pending_id: str,
        x_sre_agent_approver_token: str | None,
    ) -> dict[str, object]:
        incident = _incident_or_404(incident_id)
        policy, executor = _approvals_or_409()
        if tier3_only:
            raise HTTPException(
                status_code=409,
                detail=(
                    "approvals are disabled in hosted demo mode; "
                    "only the Tier 3 demo grant can run an action"
                ),
            )
        approver = _authenticated_approver(x_sre_agent_approver_token)
        pending = _pending_or_404(incident_id, pending_id)
        # One clock reading for the approval and the run, so an
        # approval granted just inside its window cannot expire
        # between the two steps.
        moment = approvals_module._utcnow()
        # The run happens under the incident's action lock too, so a
        # second fix for this incident cannot pass its DIAGNOSED check
        # while this one is still running and has not yet moved it to
        # mitigating.
        with action_locks.get(incident.id):
            with decision_lock:
                if pending.id in decisions:
                    raise HTTPException(
                        status_code=409,
                        detail="this approval has already been decided; "
                        "propose the action again for a new approval",
                    )
                if incident.status is not IncidentStatus.DIAGNOSED:
                    # A proposal is made for a diagnosed incident, so it
                    # may only run while that diagnosis still stands. If
                    # the alert recovered, a human was handed the
                    # incident (escalated), another fix is already
                    # running, or diagnosis restarted, the pending
                    # action no longer applies; propose it again against
                    # the current diagnosis instead.
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"this incident is {incident.status.value}, not "
                            "diagnosed; the pending action no longer applies "
                            "and nothing was run"
                        ),
                    )
                try:
                    grant, allowed = approve_pending(
                        pending,
                        approved_by=approver,
                        policy=policy,
                        audit_log=audit,
                        incident_target=incident.target,
                        now=moment,
                    )
                except ApprovalError as exc:
                    status_code = 403 if isinstance(exc, ApprovalDenied) else 409
                    raise HTTPException(
                        status_code=status_code, detail=str(exc)
                    ) from exc
                # The grant is spent by the run attempt, success or failure
                # (see approvals.execute_approved), so the pending action
                # is decided from here on either way.
                decisions[pending.id] = "approved"
                incident_store.save_approval(pending, "approved")
            try:
                run_result = execute_approved(
                    executor, pending, grant, allowed, now=moment
                )
            except ApprovalError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
            except RunbookError as exc:
                raise HTTPException(
                    status_code=422,
                    detail=f"the approved action could not run: {exc}",
                ) from exc
            incident.add_evidence(run_result.to_evidence())
            if incident.status is IncidentStatus.DIAGNOSED:
                incident.transition(IncidentStatus.MITIGATING)
            incident_store.save(incident)
        return {
            "pending_id": pending.id,
            "decision": "approved",
            "approved_by": grant.approved_by,
            "runbook_id": pending.action.runbook_id,
            "summary": run_result.summary,
            "incident_status": incident.status.value,
        }

    @app.post(
        "/incidents/{incident_id}/approvals/{pending_id}/reject",
        dependencies=guarded,
    )
    def reject_action(
        incident_id: str,
        pending_id: str,
        body: ApprovalDecisionRequest | None = None,
        x_sre_agent_approver_token: str | None = Header(
            default=None, alias=APPROVER_TOKEN_HEADER
        ),
    ) -> dict[str, object]:
        incident = _incident_or_404(incident_id)
        _approvals_or_409()
        if tier3_only:
            raise HTTPException(
                status_code=409,
                detail=(
                    "approvals are disabled in hosted demo mode; "
                    "only the Tier 3 demo grant can run an action"
                ),
            )
        approver = _authenticated_approver(x_sre_agent_approver_token)
        pending = _pending_or_404(incident_id, pending_id)
        with decision_lock:
            if pending.id in decisions:
                raise HTTPException(
                    status_code=409,
                    detail="this approval has already been decided",
                )
            # A rejection is a human decision too: record it, with the
            # rejecter's name, in the audit log like an approval.
            audit.record_decision(
                incident_id=pending.incident_id,
                action=pending.action,
                result=PolicyResult(
                    decision=Decision.DENY,
                    reason=f"rejected by {approver} (Tier 2)",
                    action_class=classify_action(pending.action.runbook_id),
                ),
            )
            decisions[pending.id] = "rejected"
            incident_store.save_approval(pending, "rejected")
        metrics.approval("rejected")
        return {
            "pending_id": pending.id,
            "decision": "rejected",
            "rejected_by": approver,
            "runbook_id": pending.action.runbook_id,
            "summary": None,
            "incident_status": incident.status.value,
        }

    return app


# The shipped app is the demo server: it diagnoses new incidents
# from the seeded demo tool layer's data (see tools.demo_tool_layer),
# with the seeded demo read adapters selected as extra evidence
# sources and the seeded demo memory attached as advice, and serves
# live approvals against the seeded demo workloads, under a Tier 2
# policy for the demo environment. Its approve and reject endpoints
# stay disabled until the operator configures approver credentials
# (SRE_AGENT_APPROVER_TOKENS). It passes no diagnosis backend,
# so its diagnoses come from the deterministic backend — the
# language-model backend is off in the shipped server.
_demo_backend = demo_runbooks()[1]
app = create_app(
    tool_layer=demo_tool_layer(),
    adapters=demo_adapter_sources(),
    memory=demo_incident_memory(),
    approval_policy=demo_tier2_policy(),
    runbook_backend=_demo_backend,
)
