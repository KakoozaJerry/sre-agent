"""The one budget the agent enforces, in one place.

The reasoning loop counts steps: each read-only question it asks
about an incident is one step, and when the step budget runs out
before its fixed plan finishes, it stops and escalates to a human
with the evidence gathered so far. That is the only per-incident
budget this build enforces. There is no wall-clock budget and no
model-token budget, so none is claimed here or in the docs; if one
is ever added, it lands with the code that enforces it.
"""

from __future__ import annotations

from pydantic import BaseModel


class Budgets(BaseModel):
    """Per-incident hard limits. On exhaustion the agent escalates."""

    max_steps: int = 25
