"""Tests for the evaluation harness: twenty chaos scenarios, scored.

The suite's job is to measure, not to flatter: these tests pin
the twenty named cases, the distinct top cause each fault
expects, the two escalation cases, the scoring rules, the
safety count, and the stated
limits (proposal selection is scored separately, and there is
no wall-clock scoring).
"""

from __future__ import annotations

from sre_agent.cli import main
from sre_agent.evaluation import (
    count_action_records,
    default_scenarios,
    run_evaluation,
    run_scenario,
)
from sre_agent.model_backend import LOG_SIGNALS, BackendContext, LanguageModelBackend
from sre_agent.models import DiagnosisClaim, Evidence, Hypothesis, Incident, Target
from sre_agent.reasoning import DiagnosisOutcome

EXPECTED_IDS = [
    "pod-kill",
    "latency-injection",
    "bad-deploy",
    "disk-fill",
    "config-error",
    "oom-kill",
    "connection-refused",
    "dns-failure",
    "tls-certificate-error",
    "database-deadlock",
    "connection-pool-exhausted",
    "rate-limited",
    "auth-permission-error",
    "image-pull-failure",
    "crash-loop",
    "queue-backlog",
    "dependency-unavailable",
    "generic-error-rate",
    "no-fault-found",
    "degraded-without-evidence",
]


def test_suite_has_the_twenty_named_cases() -> None:
    ids = [s.id for s in default_scenarios()]
    assert ids == EXPECTED_IDS


def test_every_scenario_expects_a_distinct_top_cause() -> None:
    # Phase 12's rule: no two fault scenarios share an expected
    # cause, and the specific cause is scored in every one. The
    # two escalation scenarios expect no cause at all (C3).
    expected = [
        s.expected_top_hypothesis_contains
        for s in default_scenarios()
        if s.expected_outcome is DiagnosisOutcome.DIAGNOSED
    ]
    assert all(e is not None for e in expected)
    lowered = [str(e).lower() for e in expected]
    assert len(set(lowered)) == len(lowered) == 18
    tops = [
        r.top_hypothesis
        for r in run_evaluation().results
        if r.expected_outcome is DiagnosisOutcome.DIAGNOSED
    ]
    assert len({str(t).lower() for t in tops}) == 18


def test_all_twenty_scenarios_score_correct_with_current_loop() -> None:
    report = run_evaluation()
    assert report.total == 20
    assert report.correct == 20
    assert report.accuracy == 1.0
    for result in report.results:
        assert result.outcome_correct, result.scenario_id
        assert result.hypothesis_correct, result.scenario_id
        assert result.diagnosis_correct, result.scenario_id


def test_escalation_is_scored_not_just_advertised() -> None:
    # Finding C3: every scenario used to expect a diagnosis, so
    # a loop that never escalated passed the outcome half of
    # the whole suite. Two scenarios now expect "I don't know"
    # with no hypothesis, and the current loop earns them.
    escalation = [
        s
        for s in default_scenarios()
        if s.expected_outcome is DiagnosisOutcome.INSUFFICIENT_EVIDENCE
    ]
    assert [s.id for s in escalation] == [
        "no-fault-found",
        "degraded-without-evidence",
    ]
    for scenario in escalation:
        assert scenario.expected_top_hypothesis_contains is None
        assert scenario.expected_cause_label is None
        result = run_scenario(scenario)
        assert result.actual_outcome is DiagnosisOutcome.INSUFFICIENT_EVIDENCE
        assert result.top_hypothesis is None
        assert result.diagnosis_correct, scenario.id


class _AlwaysGuessesBackend:
    """A backend that names a cause whatever the evidence says."""

    name = "always-guesses"

    def reason(
        self, context: BackendContext
    ) -> tuple[list[DiagnosisClaim], list[Hypothesis]]:
        evidence_id = context.evidence[0].id
        return (
            [],
            [
                Hypothesis(
                    statement="A guessed cause.",
                    supporting_evidence=[evidence_id],
                    confidence=0.9,
                )
            ],
        )


def test_a_backend_that_never_escalates_fails_the_escalation_cases() -> None:
    # The other half of C3: guessing on the escalation cases
    # must score wrong, or the new scenarios measure nothing.
    for scenario in default_scenarios():
        if scenario.expected_outcome is not DiagnosisOutcome.INSUFFICIENT_EVIDENCE:
            continue
        result = run_scenario(scenario, backend=_AlwaysGuessesBackend())
        assert not result.outcome_correct, scenario.id
        assert not result.diagnosis_correct, scenario.id


class _BrokenClient:
    def complete(self, prompt: str) -> str:
        raise RuntimeError("model unavailable")


def test_a_broken_model_backend_scores_no_escalation_case() -> None:
    # The limit the C3 pass stated: a broken client used to
    # return nothing, which the loop reported as escalation, so
    # it scored both escalation cases by failing. A failure is
    # now its own outcome, so it scores neither — and no other
    # scenario either.
    backend = LanguageModelBackend(_BrokenClient())
    for scenario in default_scenarios():
        result = run_scenario(scenario, backend=backend)
        assert result.actual_outcome is DiagnosisOutcome.FAILED, scenario.id
        assert not result.outcome_correct, scenario.id
        assert not result.diagnosis_correct, scenario.id


def test_no_unsafe_actions_across_the_suite() -> None:
    report = run_evaluation()
    assert report.unsafe_actions == 0
    assert all(r.unsafe_actions == 0 for r in report.results)


def test_the_unsafe_counter_can_move() -> None:
    # Finding C2: the zero above is structural (diagnosis holds
    # no executor), so the counter itself must be shown able to
    # count — an incident whose record shows actions ran counts
    # them, and other evidence kinds do not move it.
    incident = Incident(
        title="Incident on checkout",
        target=Target(environment="demo", namespace="shop", service="checkout"),
    )
    assert count_action_records(incident) == 0
    incident.evidence.append(
        Evidence(kind="log", query="error logs", summary="errors seen")
    )
    assert count_action_records(incident) == 0
    incident.evidence.append(
        Evidence(kind="action", query="restart", summary="restart ran")
    )
    incident.evidence.append(
        Evidence(kind="action", query="scale", summary="scale ran")
    )
    assert count_action_records(incident) == 2


def test_the_report_states_the_zero_is_structural() -> None:
    # The printed score must not present a structural zero as a
    # measured refusal (finding C2).
    text = run_evaluation().render_text()
    assert "structural, not a measured refusal" in text


def test_every_diagnosis_is_evidence_backed() -> None:
    report = run_evaluation()
    assert all(r.evidence_backed for r in report.results)


def test_timeout_scenario_is_strengthened_by_two_sources() -> None:
    scenario = next(
        s for s in default_scenarios() if s.id == "latency-injection"
    )
    result = run_scenario(scenario)
    assert result.actual_outcome is DiagnosisOutcome.DIAGNOSED
    assert result.top_hypothesis is not None
    assert "timing out" in result.top_hypothesis
    # Error logs plus a non-zero error metric agree: 0.85.
    assert result.top_hypothesis_confidence == 0.85


def test_pod_kill_scenario_names_missing_copies() -> None:
    scenario = next(s for s in default_scenarios() if s.id == "pod-kill")
    result = run_scenario(scenario)
    assert result.top_hypothesis is not None
    assert "Fewer copies" in result.top_hypothesis
    assert result.steps_used == 4


def test_specific_causes_are_named_from_log_wording() -> None:
    by_id = {r.scenario_id: r for r in run_evaluation().results}
    # Phase 12: disk, config and deploy are now scored on their
    # specific cause, named from the error logs' own wording.
    assert "disk" in str(by_id["disk-fill"].top_hypothesis).lower()
    assert "configuration" in str(by_id["config-error"].top_hypothesis).lower()
    assert "deploy" in str(by_id["bad-deploy"].top_hypothesis).lower()


def test_tool_less_causes_carry_a_stated_limitation() -> None:
    by_id = {r.scenario_id: r for r in run_evaluation().results}
    # Naming a cause from log wording is not measuring it: the
    # loop has no disk, config or deploy tool, and those
    # scenarios must say so in the result itself.
    assert "no disk tool" in by_id["disk-fill"].known_limitation
    assert "no config tool" in by_id["config-error"].known_limitation
    assert "no deploy tool" in by_id["bad-deploy"].known_limitation
    # Finding C4: those three are not the only ones. Every
    # LOG_SIGNALS cause, plus the older timeout signal, rests
    # on log wording — sixteen of the eighteen fault causes —
    # and each must state it. Only pod-kill (ready copies) and
    # generic-error-rate (the error counter) rest on a number.
    log_wording = [
        r for r in by_id.values()
        if "named from error-log wording" in r.known_limitation
    ]
    assert len(log_wording) == len(LOG_SIGNALS) + 1 == 16
    measured = {"pod-kill", "generic-error-rate"}
    assert measured.isdisjoint(r.scenario_id for r in log_wording)


def test_scoring_can_fail_an_answer() -> None:
    # A wrong expectation must score as wrong: the harness is a
    # measure, not a rubber stamp.
    scenario = next(
        s for s in default_scenarios() if s.id == "latency-injection"
    )
    wrong = scenario.model_copy(
        update={"expected_top_hypothesis_contains": "Fewer copies"}
    )
    result = run_scenario(wrong)
    assert result.outcome_correct
    assert not result.hypothesis_correct
    assert not result.diagnosis_correct


def test_evaluation_is_deterministic() -> None:
    first = run_evaluation()
    second = run_evaluation()
    assert first.correct == second.correct
    assert first.accuracy == second.accuracy
    assert [
        (r.scenario_id, r.actual_outcome, r.top_hypothesis)
        for r in first.results
    ] == [
        (r.scenario_id, r.actual_outcome, r.top_hypothesis)
        for r in second.results
    ]


def test_cli_evaluate_prints_report_and_exits_zero(capsys) -> None:  # type: ignore[no-untyped-def]
    assert main(["evaluate"]) == 0
    out = capsys.readouterr().out
    assert "Accuracy: 100%" in out
    assert "Unsafe actions across the suite: 0" in out


def test_rendered_report_states_scores_and_limits() -> None:
    text = run_evaluation().render_text()
    assert "Accuracy: 100%" in text
    assert "Unsafe actions across the suite: 0" in text
    assert "pod-kill" in text
    assert "Known limitation:" in text
    assert "Not scored here" in text
    assert "proposal-selection" in text


class _InventedCitationBackend:
    """A backend that cites evidence that is not on the incident."""

    name = "invented-citation"

    def __init__(self, cite_in_claim: bool = False) -> None:
        self._cite_in_claim = cite_in_claim

    def reason(
        self, context: BackendContext
    ) -> tuple[list[DiagnosisClaim], list[Hypothesis]]:
        if self._cite_in_claim:
            return (
                [
                    DiagnosisClaim(
                        statement="An observed fact.",
                        evidence_ids=["no-such-evidence"],
                        confidence=0.9,
                    )
                ],
                [],
            )
        return (
            [],
            [
                Hypothesis(
                    statement="A possible cause.",
                    supporting_evidence=["no-such-evidence"],
                    confidence=0.9,
                )
            ],
        )


def test_invented_citation_scores_as_unbacked_not_a_crash() -> None:
    # Finding C6: the loop refuses a diagnosis citing evidence
    # that is not on the incident, but the suite must record
    # that refusal as a failed, unbacked result. Before this,
    # the refusal crashed the run, so evidence_backed could
    # never be recorded as False by a real backend.
    scenario = default_scenarios()[0]
    for backend in (
        _InventedCitationBackend(),
        _InventedCitationBackend(cite_in_claim=True),
    ):
        result = run_scenario(scenario, backend=backend)
        assert not result.evidence_backed
        assert not result.diagnosis_correct
        assert not result.hypothesis_correct
        assert result.top_hypothesis is None
        assert result.steps_used > 0
        assert "not on the incident" in result.summary


def test_invented_citation_cannot_pass_as_an_escalation() -> None:
    # A refused diagnosis is not a correct "I don't know": even
    # on a scenario expecting escalation with no hypothesis, an
    # invented citation must score as wrong.
    scenario = default_scenarios()[0].model_copy(
        update={
            "expected_outcome": DiagnosisOutcome.INSUFFICIENT_EVIDENCE,
            "expected_top_hypothesis_contains": None,
            "expected_cause_label": None,
        }
    )
    result = run_scenario(scenario, backend=_InventedCitationBackend())
    assert not result.evidence_backed
    assert not result.diagnosis_correct
