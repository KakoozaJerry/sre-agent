"""The agent's own metrics, in the Prometheus text format.

In plain words: the agent watches other services, and this module
lets something watch the agent. ``GET /metrics`` answers with plain
text a Prometheus server can scrape — no client library, no new
dependency (ROADMAP M3.1, M3.2).

What it shows, all counted since this server process started
except the incident gauge, which is read from the store each time:

- ``sre_agent_incidents{state=...}`` — incidents in each state now.
- ``sre_agent_alerts_total{result=...}`` — what ingestion did with
  each alert (created, grouped, duplicate, resolved,
  instance_recovered, or nothing to close).
- ``sre_agent_diagnoses_total{outcome=...}`` — diagnosed, escalated
  (the loop said "I don't know"), or failed (the loop raised).
- ``sre_agent_escalations_total`` — the escalated diagnoses again, as
  its own series, because an alert on it is the obvious one to write.
- ``sre_agent_policy_decisions_total{decision=...}`` — every policy
  decision written to the audit log (allow, require_approval, deny).
  A human rejection is recorded as a deny, so it is counted here too.
- ``sre_agent_approvals_total{outcome=...}`` — approved, rejected, or
  refused (an approval that could not stand: expired, already
  decided, the incident moved on, or the policy now denies it).
- ``sre_agent_time_to_diagnosis_seconds`` — a histogram of the time
  from an incident being opened to the end of its diagnosis, with
  an ``outcome`` label. PLAN.md Section 9's target ("median under 2
  minutes") is read from it, for example with
  ``histogram_quantile(0.5, sum by (le) (rate(sre_agent_time_to_diagnosis_seconds_bucket[1h])))``.

No label carries an incident title, a service name or any other
text from an alert: every label value comes from a fixed list in
this module, so the output cannot grow without bound or leak alert
text.
"""

from __future__ import annotations

import threading
from collections.abc import Iterable

from .models import Incident, IncidentStatus

ALERT_RESULTS = (
    "created",
    "grouped",
    "duplicate",
    "resolved",
    "instance_recovered",
    "nothing_to_close",
)
DIAGNOSIS_OUTCOMES = ("diagnosed", "escalated", "failed")
POLICY_DECISIONS = ("allow", "require_approval", "deny")
APPROVAL_OUTCOMES = ("approved", "rejected", "refused")
# Seconds. Section 9's target, two minutes, sits on a bucket edge.
DIAGNOSIS_BUCKETS = (1.0, 5.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


def _format(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


class AgentMetrics:
    """Counters and one histogram, safe to update from many threads."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._alerts = dict.fromkeys(ALERT_RESULTS, 0)
        self._diagnoses = dict.fromkeys(DIAGNOSIS_OUTCOMES, 0)
        self._approvals = dict.fromkeys(APPROVAL_OUTCOMES, 0)
        self._buckets = {
            outcome: [0] * len(DIAGNOSIS_BUCKETS) for outcome in DIAGNOSIS_OUTCOMES
        }
        self._sum = dict.fromkeys(DIAGNOSIS_OUTCOMES, 0.0)
        self._count = dict.fromkeys(DIAGNOSIS_OUTCOMES, 0)

    def alert(self, result: str) -> None:
        if result not in self._alerts:
            raise ValueError(f"unknown alert result: {result!r}")
        with self._lock:
            self._alerts[result] += 1

    def diagnosis(self, outcome: str, seconds: float) -> None:
        """Count one diagnosis and add its time to the histogram."""
        if outcome not in self._diagnoses:
            raise ValueError(f"unknown diagnosis outcome: {outcome!r}")
        seconds = max(0.0, seconds)
        with self._lock:
            self._diagnoses[outcome] += 1
            for index, edge in enumerate(DIAGNOSIS_BUCKETS):
                if seconds <= edge:
                    self._buckets[outcome][index] += 1
            self._sum[outcome] += seconds
            self._count[outcome] += 1

    def approval(self, outcome: str) -> None:
        if outcome not in self._approvals:
            raise ValueError(f"unknown approval outcome: {outcome!r}")
        with self._lock:
            self._approvals[outcome] += 1

    def render(
        self,
        incidents: Iterable[Incident],
        policy_decisions: dict[str, int],
    ) -> str:
        """The whole exposition, as Prometheus reads it."""
        states = dict.fromkeys((s.value for s in IncidentStatus), 0)
        for incident in incidents:
            states[incident.status.value] += 1
        with self._lock:
            alerts = dict(self._alerts)
            diagnoses = dict(self._diagnoses)
            approvals = dict(self._approvals)
            buckets = {k: list(v) for k, v in self._buckets.items()}
            sums = dict(self._sum)
            counts = dict(self._count)
        lines: list[str] = []

        def family(name: str, kind: str, help_text: str) -> None:
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} {kind}")

        family("sre_agent_incidents", "gauge", "Incidents in each state now.")
        for state, value in states.items():
            lines.append(f'sre_agent_incidents{{state="{state}"}} {value}')
        family(
            "sre_agent_alerts_total", "counter", "What ingestion did with each alert."
        )
        for result, value in alerts.items():
            lines.append(f'sre_agent_alerts_total{{result="{result}"}} {value}')
        family(
            "sre_agent_diagnoses_total", "counter", "Diagnoses run, by outcome."
        )
        for outcome, value in diagnoses.items():
            lines.append(f'sre_agent_diagnoses_total{{outcome="{outcome}"}} {value}')
        family(
            "sre_agent_escalations_total",
            "counter",
            "Diagnoses that ended by handing the incident to a human.",
        )
        lines.append(f"sre_agent_escalations_total {diagnoses['escalated']}")
        family(
            "sre_agent_policy_decisions_total",
            "counter",
            "Policy decisions written to the audit log, by decision.",
        )
        for decision in POLICY_DECISIONS:
            value = policy_decisions.get(decision, 0)
            lines.append(
                f'sre_agent_policy_decisions_total{{decision="{decision}"}} {value}'
            )
        family(
            "sre_agent_approvals_total", "counter", "Human approval steps, by outcome."
        )
        for outcome, value in approvals.items():
            lines.append(f'sre_agent_approvals_total{{outcome="{outcome}"}} {value}')
        family(
            "sre_agent_time_to_diagnosis_seconds",
            "histogram",
            "Seconds from an incident opening to the end of its diagnosis.",
        )
        name = "sre_agent_time_to_diagnosis_seconds"
        for outcome in DIAGNOSIS_OUTCOMES:
            for edge, value in zip(DIAGNOSIS_BUCKETS, buckets[outcome], strict=True):
                lines.append(
                    f'{name}_bucket{{outcome="{outcome}",le="{_format(edge)}"}} {value}'
                )
            lines.append(
                f'{name}_bucket{{outcome="{outcome}",le="+Inf"}} {counts[outcome]}'
            )
            lines.append(f'{name}_sum{{outcome="{outcome}"}} {_format(sums[outcome])}')
            lines.append(f'{name}_count{{outcome="{outcome}"}} {counts[outcome]}')
        return "\n".join(lines) + "\n"
