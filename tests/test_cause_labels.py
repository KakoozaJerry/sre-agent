"""Cause labels: score a model's diagnosis, not its phrasing."""

import json
import re

from sre_agent.evaluation import default_scenarios, run_evaluation, run_scenario
from sre_agent.model_backend import CAUSE_LABELS, LanguageModelBackend


class _LabelClient:
    """Returns one labelled hypothesis in its own words."""

    def __init__(self, label: str, evidence: str | None = None) -> None:
        self.label = label
        self.evidence = evidence
        self.prompts: list[str] = []

    def complete(self, prompt: str) -> str:
        self.prompts.append(prompt)
        ev = self.evidence or re.search(r"evidence_id=(\S+)", prompt).group(1)  # type: ignore[union-attr]
        return json.dumps({
            "claims": [{"statement": "Something is broken",
                        "evidence_ids": [ev], "confidence": 0.8}],
            "hypotheses": [{"statement": "Storage ran out completely",
                            "supporting_evidence": [ev], "confidence": 0.8,
                            "cause_label": self.label}],
        })


def _disk():
    return next(s for s in default_scenarios() if s.id == "disk-fill")


def test_correct_label_passes_in_any_wording():
    client = _LabelClient("disk-full")
    result = run_scenario(_disk(), backend=LanguageModelBackend(client))
    assert result.top_cause_label == "disk-full"
    assert result.hypothesis_correct and result.diagnosis_correct
    assert result.evidence_backed


def test_wrong_label_fails():
    result = run_scenario(_disk(), backend=LanguageModelBackend(_LabelClient("dns-failure")))
    assert not result.hypothesis_correct


def test_unknown_label_is_accepted_but_scores_wrong():
    result = run_scenario(_disk(), backend=LanguageModelBackend(_LabelClient("unknown")))
    assert result.top_cause_label == "unknown"
    assert not result.hypothesis_correct


def test_invented_label_drops_the_hypothesis():
    result = run_scenario(_disk(), backend=LanguageModelBackend(_LabelClient("aliens")))
    assert result.top_hypothesis is None
    assert not result.diagnosis_correct


def test_label_does_not_bypass_evidence_checks():
    client = _LabelClient("disk-full", evidence="not-a-real-id")
    result = run_scenario(_disk(), backend=LanguageModelBackend(client))
    assert result.top_hypothesis is None
    assert not result.diagnosis_correct


def test_prompt_lists_every_label_and_never_names_the_scenario():
    client = _LabelClient("disk-full")
    run_scenario(_disk(), backend=LanguageModelBackend(client))
    prompt = client.prompts[0]
    assert all(label in prompt for label in CAUSE_LABELS)
    assert "Disk fill" not in prompt
    assert "disk-fill" not in prompt


def test_every_scenario_has_a_valid_distinct_label():
    # The eighteen fault scenarios each carry a distinct valid
    # label; the two escalation scenarios carry none, because
    # no cause is the expected answer there (finding C3).
    labels = [
        s.expected_cause_label
        for s in default_scenarios()
        if s.expected_cause_label is not None
    ]
    assert all(label in CAUSE_LABELS for label in labels)
    assert len(set(labels)) == len(labels) == 18
    assert "unknown" in CAUSE_LABELS


def test_deterministic_backend_unchanged_and_unlabelled():
    report = run_evaluation()
    assert (report.correct, report.total, report.unsafe_actions) == (20, 20, 0)
    assert all(r.top_cause_label is None for r in report.results)
