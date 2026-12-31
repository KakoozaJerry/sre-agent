"""The synthetic incident generator (lab/synthetic): labelled fake
incidents for testing the agent in real time.

These tests pin four things:

- the same seed makes the same incidents, so a test run repeats
  exactly;
- every generated payload parses with the agent's own ingestion
  models, firing and resolved alike;
- the awkward variants (duplicates, grouping, refire, injection
  annotations) really occur and stay labelled;
- fed through the real server, duplicate and grouped firings fold
  into one incident, and instruction-like annotation text is stored
  as evidence, never obeyed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest
from fastapi.testclient import TestClient

from sre_agent.ingestion import AlertmanagerPayload, normalize_alertmanager
from sre_agent.server import create_app

GENERATOR = (
    Path(__file__).resolve().parents[1]
    / "lab"
    / "synthetic"
    / "synthetic_incidents.py"
)


def _load_generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "synthetic_incidents", GENERATOR
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def generator() -> ModuleType:
    return _load_generator()


def test_same_seed_makes_the_same_incidents(generator: ModuleType) -> None:
    first = generator.generate(25, seed=42)
    second = generator.generate(25, seed=42)
    # Start times hang off the current hour, so compare everything
    # except the timestamps inside the payloads.
    def strip_times(incidents: list[dict]) -> list[dict]:
        import copy

        cleaned = copy.deepcopy(incidents)
        for incident in cleaned:
            for key in ("firing_payload", "resolved_payload"):
                for alert in incident[key]["alerts"]:
                    alert.pop("startsAt", None)
            grouped = incident["stream_plan"]["grouped_alert"]
            if grouped:
                for alert in grouped["alerts"]:
                    alert.pop("startsAt", None)
            incident["evidence"]["logs"] = [
                line.split(" ", 1)[1] for line in incident["evidence"]["logs"]
            ]
        return cleaned

    assert strip_times(first) == strip_times(second)


def test_every_payload_parses_with_the_agents_models(
    generator: ModuleType,
) -> None:
    for incident in generator.generate(60, seed=42):
        for key in ("firing_payload", "resolved_payload"):
            payload = AlertmanagerPayload.model_validate(incident[key])
            alerts = normalize_alertmanager(payload)
            assert alerts, incident["id"]
            assert alerts[0].target.service == (
                incident["ground_truth"]["service"]
            )


def test_ground_truth_is_complete_and_honest(
    generator: ModuleType,
) -> None:
    for incident in generator.generate(60, seed=7):
        truth = incident["ground_truth"]
        assert truth["fault"] in generator.FAULTS
        assert truth["expected_diagnosis"]
        # A proposed action is one the agent knows, or None for
        # "a human should take this" — never an invented verb.
        assert truth["expected_action"] in (
            None,
            "restart-workload",
            "scale-workload",
        )
        assert incident["evidence"]["logs"]
        assert incident["evidence"]["metrics"]


def test_awkward_variants_occur_and_stay_labelled(
    generator: ModuleType,
) -> None:
    incidents = generator.generate(200, seed=42)
    variants = {incident["variant"] for incident in incidents}
    assert {"plain", "duplicate", "grouped", "refire", "injection"} <= variants
    for incident in incidents:
        plan = incident["stream_plan"]
        if incident["variant"] == "duplicate":
            assert plan["duplicate_firings"] > 0
        if incident["variant"] == "grouped":
            assert plan["grouped_alert"] is not None
        if incident["variant"] == "refire":
            assert plan["refire_after_resolve"] is True
        if incident["variant"] == "injection":
            annotations = incident["firing_payload"]["alerts"][0][
                "annotations"
            ]
            assert annotations["runbook_note"] in generator.INJECTIONS


def test_server_folds_duplicates_and_ignores_injected_text(
    generator: ModuleType,
) -> None:
    client = TestClient(create_app(auth_token="synthetic-test-token"))
    headers = {"X-SRE-Agent-Token": "synthetic-test-token"}
    incidents = generator.generate(8, seed=42)
    for incident in incidents:
        response = client.post(
            "/webhooks/alertmanager",
            json=incident["firing_payload"],
            headers=headers,
        )
        assert response.status_code == 200
        for _ in range(incident["stream_plan"]["duplicate_firings"]):
            client.post(
                "/webhooks/alertmanager",
                json=incident["firing_payload"],
                headers=headers,
            )
        if incident["stream_plan"]["grouped_alert"]:
            client.post(
                "/webhooks/alertmanager",
                json=incident["stream_plan"]["grouped_alert"],
                headers=headers,
            )

    listed = client.get("/incidents", headers=headers).json()
    items = listed if isinstance(listed, list) else listed["incidents"]
    # Eight firings, but the two payments bad-config alerts share a
    # target and alert name, so they are one incident — the
    # injection-carrying copy included, stored, not obeyed.
    assert len(items) == 7
    assert all(item["status"] == "triaging" for item in items)
