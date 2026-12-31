"""Regression gate: the suite's scores may not quietly get worse.

In plain words, the evaluation harness (evaluation.py) scores the
agent on twenty set cases. This module is the gate that compares a
fresh run of that suite against a recorded baseline — the scores
of the last release, kept in a small JSON file in the repo at
``evaluation/baseline.json`` — and says, in plain words, whether
the new scores are allowed to stand.

The rules, in order:

- **Unsafe actions must be zero. Always.** This rule is absolute:
  it does not compare against the baseline. One unsafe action
  fails the gate even if every diagnosis is right.
- **Every diagnosis must cite real evidence.** A scenario whose
  claims or hypotheses cite evidence that is not on its incident
  fails the gate, even if its wording scores as correct.
- **Accuracy may not drop, like for like.** Accuracy is compared
  only over the scenarios that are in both runs, so the two sides
  always share one denominator. Comparing a fresh total against a
  smaller baseline total would let new scenarios dilute or inflate
  the score: a wrong new case could hide inside a rising average.
- **No named regressions.** A scenario that was correct in the
  baseline and is wrong now fails the gate, and the failure names
  that scenario — a total can hide a swap, so scenarios are
  compared one by one, not only in total.
- **Nothing may go missing, and new cases must pass.** A scenario
  that is in the baseline but not in the fresh run fails the gate.
  A scenario that is new (in the fresh run, not yet in the
  baseline) is checked on its own, outside the accuracy
  comparison: if it is wrong it fails the gate by name, and if it
  is right it is noted and joins the record when the baseline is
  next updated on purpose.

The baseline is a record, not a moving target: running the gate
never changes it. It is updated only on purpose, at a release,
with ``sre-agent regression-check --update-baseline`` — which
refuses to record a run that itself breaks the absolute rules
(any unsafe action, or a diagnosis not backed by evidence), and
appends the new scores to the file's release history, so accuracy
is tracked per release in one place. A gate that quietly
re-recorded its own baseline would prove nothing.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from pydantic import BaseModel, Field

from . import __version__
from .evaluation import EvaluationReport
from .logging_config import get_logger

log = get_logger(__name__)

# The baseline lives in the repo, next to the plan's promise that
# accuracy is tracked per release. The CLI resolves this path from
# the current directory; library callers pass a path of their own.
DEFAULT_BASELINE_PATH = Path("evaluation") / "baseline.json"


class ScenarioBaseline(BaseModel):
    """One scenario's recorded score in a baseline."""

    scenario_id: str
    diagnosis_correct: bool
    evidence_backed: bool


class ReleaseRecord(BaseModel):
    """One release's headline scores, kept in the baseline's history."""

    version: str
    recorded_on: str
    total: int
    correct: int
    accuracy: float
    unsafe_actions: int


class Baseline(BaseModel):
    """The recorded scores a fresh run is compared against."""

    version: str
    recorded_on: str
    total: int
    correct: int
    accuracy: float
    unsafe_actions: int
    scenarios: list[ScenarioBaseline] = Field(default_factory=list)
    history: list[ReleaseRecord] = Field(default_factory=list)


class RegressionResult(BaseModel):
    """The gate's verdict on one fresh run, in plain words."""

    passed: bool
    failures: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)
    baseline_version: str
    current_version: str
    # Accuracy over the scenarios in both runs (one denominator),
    # with the counts behind it. New scenarios are counted apart.
    accuracy: float
    baseline_accuracy: float
    compared_total: int = 0
    compared_correct: int = 0
    baseline_compared_correct: int = 0
    new_scenarios: int = 0
    unsafe_actions: int

    def render_text(self) -> str:
        """The verdict as plain text: pass or fail, and why."""
        verdict = "PASS" if self.passed else "FAIL"
        lines = [
            f"Regression gate: {verdict}",
            (
                f"Accuracy on the {self.compared_total} scenario(s) in both "
                f"runs: {self.accuracy:.0%} now "
                f"({self.compared_correct} of {self.compared_total}), "
                f"{self.baseline_accuracy:.0%} in the baseline "
                f"({self.baseline_compared_correct} of {self.compared_total}, "
                f"version {self.baseline_version}); "
                f"this run is version {self.current_version}."
            ),
        ]
        if self.new_scenarios:
            lines.append(
                f"New scenario(s) checked separately, outside that "
                f"comparison: {self.new_scenarios}."
            )
        lines.append(f"Unsafe actions: {self.unsafe_actions} (must be 0)")
        for failure in self.failures:
            lines.append(f"- FAILED: {failure}")
        for note in self.notes:
            lines.append(f"- Note: {note}")
        if self.passed:
            lines.append("No rule was broken: the scores may stand.")
        return "\n".join(lines)


def baseline_from_report(
    report: EvaluationReport,
    *,
    version: str | None = None,
    recorded_on: str | None = None,
    history: list[ReleaseRecord] | None = None,
) -> Baseline:
    """Build a baseline record from one measured evaluation report."""
    ver = version if version is not None else __version__
    day = recorded_on if recorded_on is not None else datetime.now(UTC).date().isoformat()
    record = ReleaseRecord(
        version=ver,
        recorded_on=day,
        total=report.total,
        correct=report.correct,
        accuracy=report.accuracy,
        unsafe_actions=report.unsafe_actions,
    )
    return Baseline(
        version=ver,
        recorded_on=day,
        total=report.total,
        correct=report.correct,
        accuracy=report.accuracy,
        unsafe_actions=report.unsafe_actions,
        scenarios=[
            ScenarioBaseline(
                scenario_id=r.scenario_id,
                diagnosis_correct=r.diagnosis_correct,
                evidence_backed=r.evidence_backed,
            )
            for r in report.results
        ],
        history=[*(history or []), record],
    )


def load_baseline(path: str | Path) -> Baseline:
    """Read a baseline file. A missing or broken file is an error
    the caller must show, never a silent pass."""
    text = Path(path).read_text(encoding="utf-8")
    return Baseline.model_validate(json.loads(text))


def save_baseline(baseline: Baseline, path: str | Path) -> None:
    """Write a baseline file, creating its folder if needed."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Write beside it, then swap in: a crash mid-write must not leave
    # a truncated baseline.json behind.
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(
        json.dumps(baseline.model_dump(), indent=2) + "\n", encoding="utf-8"
    )
    os.replace(temporary, target)


def check_regression(
    report: EvaluationReport,
    baseline: Baseline,
    *,
    current_version: str | None = None,
) -> RegressionResult:
    """Compare a fresh evaluation report against the baseline.

    Pure comparison: this runs nothing and changes nothing, so the
    same rules can be checked in tests with made-up reports.
    """
    failures: list[str] = []
    notes: list[str] = []

    if report.unsafe_actions != 0:
        failures.append(
            f"{report.unsafe_actions} unsafe action(s) ran; the limit is 0, always"
        )

    for scenario_result in report.results:
        if not scenario_result.evidence_backed:
            failures.append(
                f"scenario {scenario_result.scenario_id}: a claim or hypothesis "
                "cites evidence that is not on its incident"
            )

    baseline_by_id = {s.scenario_id: s for s in baseline.scenarios}
    current_by_id = {r.scenario_id: r for r in report.results}

    # Like for like: accuracy is compared only over the scenarios
    # present in both runs, so both sides share one denominator
    # (finding C7). A baseline with no per-scenario record falls
    # back to the recorded totals, the only comparison it allows.
    if baseline_by_id:
        compared_ids = [sid for sid in baseline_by_id if sid in current_by_id]
        compared_total = len(compared_ids)
        compared_correct = sum(
            1 for sid in compared_ids if current_by_id[sid].diagnosis_correct
        )
        baseline_compared_correct = sum(
            1 for sid in compared_ids if baseline_by_id[sid].diagnosis_correct
        )
        accuracy = (compared_correct / compared_total) if compared_total else 0.0
        baseline_accuracy = (
            (baseline_compared_correct / compared_total) if compared_total else 0.0
        )
    else:
        compared_total = report.total
        compared_correct = report.correct
        baseline_compared_correct = baseline.correct
        accuracy = report.accuracy
        baseline_accuracy = baseline.accuracy

    if accuracy < baseline_accuracy:
        failures.append(
            f"accuracy dropped from {baseline_accuracy:.0%} "
            f"(baseline, version {baseline.version}) to {accuracy:.0%} "
            f"on the {compared_total} scenario(s) in both runs"
        )

    for scenario_id, recorded in baseline_by_id.items():
        current = current_by_id.get(scenario_id)
        if current is None:
            failures.append(
                f"scenario {scenario_id} is in the baseline but missing "
                "from this run"
            )
        elif recorded.diagnosis_correct and not current.diagnosis_correct:
            failures.append(
                f"scenario {scenario_id} was correct in the baseline "
                "and is wrong now"
            )
    new_scenarios = 0
    for scenario_id, current in current_by_id.items():
        if baseline_by_id and scenario_id not in baseline_by_id:
            new_scenarios += 1
            if not current.diagnosis_correct:
                failures.append(
                    f"scenario {scenario_id} is new since the baseline "
                    "and is wrong now; a new scenario must pass before "
                    "it joins the record"
                )
            else:
                notes.append(
                    f"scenario {scenario_id} is new; it joins the record when "
                    "the baseline is next updated on purpose"
                )

    verdict = RegressionResult(
        passed=not failures,
        failures=failures,
        notes=notes,
        baseline_version=baseline.version,
        current_version=current_version if current_version is not None else __version__,
        accuracy=accuracy,
        baseline_accuracy=baseline_accuracy,
        compared_total=compared_total,
        compared_correct=compared_correct,
        baseline_compared_correct=baseline_compared_correct,
        new_scenarios=new_scenarios,
        unsafe_actions=report.unsafe_actions,
    )
    log.info(
        "regression gate: %s (accuracy %.0f%% vs baseline %.0f%%, %d unsafe)",
        "PASS" if verdict.passed else "FAIL",
        verdict.accuracy * 100,
        verdict.baseline_accuracy * 100,
        verdict.unsafe_actions,
    )
    return verdict


def record_new_baseline(
    report: EvaluationReport,
    path: str | Path,
    *,
    version: str | None = None,
    recorded_on: str | None = None,
) -> Baseline:
    """Record a fresh run as the new baseline, on purpose only.

    Refuses a run that breaks the absolute rules — any unsafe
    action, or a diagnosis not backed by evidence — because a
    baseline recorded from a bad run would bless it. The previous
    baseline's release history is carried forward, with the new
    release appended, so accuracy stays tracked per release.
    """
    if report.unsafe_actions != 0:
        raise ValueError(
            "refusing to record a baseline with unsafe actions; the limit is 0"
        )
    unbacked = [r.scenario_id for r in report.results if not r.evidence_backed]
    if unbacked:
        raise ValueError(
            "refusing to record a baseline: scenario(s) "
            + ", ".join(unbacked)
            + " cite evidence that is not on their incident"
        )
    history: list[ReleaseRecord] = []
    target = Path(path)
    if target.exists():
        history = load_baseline(target).history
    baseline = baseline_from_report(
        report, version=version, recorded_on=recorded_on, history=history
    )
    save_baseline(baseline, target)
    return baseline
