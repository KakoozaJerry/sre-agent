"""The step budget has one home, and the docs claim only that budget.

Findings P3 and C5 from the code review of 22 November 2026:
``config.py`` claimed runtime settings nothing imported, including
wall-clock and model-token budgets enforced nowhere, and the safety
model repeated the claim. These tests pin the fix: the loop's
default step budget comes from ``config.Budgets``, the config holds
no unenforced budget, and neither guide claims one.
"""

from pathlib import Path

from sre_agent.config import Budgets
from sre_agent.reasoning import DEFAULT_MAX_STEPS

ROOT = Path(__file__).resolve().parents[1]


def test_loop_default_step_budget_comes_from_config() -> None:
    assert DEFAULT_MAX_STEPS == Budgets().max_steps == 25


def test_config_holds_no_unenforced_budget() -> None:
    fields = set(Budgets.model_fields)
    assert fields == {"max_steps"}


def test_docs_claim_only_the_step_budget() -> None:
    safety = (ROOT / "docs" / "safety-model.md").read_text()
    guide = (ROOT / "docs" / "operator-guide.md").read_text()
    for text in (safety, guide):
        assert "600 seconds" not in text
        assert "100,000" not in text
        assert "budgets on steps, wall-clock and tokens" not in text
    assert "step budget" in safety
    assert "step budget" in guide
