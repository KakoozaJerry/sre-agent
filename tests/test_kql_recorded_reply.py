"""ROADMAP M4.5: the Azure Monitor KQL reader against real replies.

Every file in ``tests/fixtures/log_analytics/`` is a reply that a
real Log Analytics workspace sent back, captured with the steps in
``docs/kql-recording.md`` and redacted by
``sre_agent.adapters.kql_recording`` before it was committed.
Sample bodies written from Microsoft's documentation do not belong
in that folder: they are what the other Azure tests already use.

For each recording, these tests check that:

- it carries the recording header and nothing in it still looks
  private (the same check the recording command runs);
- the live backend (``AzureLogAnalyticsBackend``), handed the
  recorded reply where the network call would be, asks for the
  right workspace path with the query and timespan, and parses
  every column and row;
- the adapter turns it into bounded, cleaned evidence.

Until the first recording is committed, the check below is
skipped with a note saying so: M4.5 is not done until it runs.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sre_agent.adapters import azure
from sre_agent.adapters.azure import (
    MAX_AZURE_ROWS,
    AzureAdapter,
    AzureLogAnalyticsBackend,
    KqlQueryRequest,
    parse_azure_response,
)
from sre_agent.adapters.kql_recording import check_recording, load_recording
from sre_agent.tools import MAX_EVIDENCE_SUMMARY_CHARS

RECORDINGS_DIR = Path(__file__).resolve().parent / "fixtures" / "log_analytics"
RECORDINGS = sorted(RECORDINGS_DIR.glob("*.json"))


def test_a_real_workspace_reply_has_been_recorded() -> None:
    if not RECORDINGS:
        pytest.skip(
            "ROADMAP M4.5 is open: no reply from a real Log Analytics workspace "
            "is recorded yet (see docs/kql-recording.md)"
        )
    assert all(p.suffix == ".json" for p in RECORDINGS)


@pytest.mark.parametrize("path", RECORDINGS, ids=[p.stem for p in RECORDINGS])
def test_recording_is_marked_real_and_holds_nothing_private(path: Path) -> None:
    recording = load_recording(path)
    assert check_recording(recording) == []


def _serve_recording(
    monkeypatch: pytest.MonkeyPatch, recording: dict[str, Any]
) -> list[dict[str, Any]]:
    """Hand the recorded reply to the live backend in place of the network."""
    calls: list[dict[str, Any]] = []

    def fake_fetch(request: Any, timeout: float) -> Any:
        calls.append(
            {
                "url": request.full_url,
                "method": request.get_method(),
                "body": json.loads(request.data.decode("utf-8")),
                "auth": request.get_header("Authorization"),
            }
        )
        # A fresh copy, decoded as the network path decodes it.
        return json.loads(json.dumps(recording["reply"]))

    monkeypatch.setattr(azure, "fetch_json", fake_fetch)
    return calls


@pytest.mark.parametrize("path", RECORDINGS, ids=[p.stem for p in RECORDINGS])
def test_live_backend_reads_every_column_and_row_of_the_real_reply(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = load_recording(path)
    calls = _serve_recording(monkeypatch, recording)
    timespan = recording.get("timespan") or "PT1H"
    backend = AzureLogAnalyticsBackend("workspace-under-test", "token", timespan=timespan)

    columns, rows = backend.fetch(recording["query"])

    assert len(calls) == 1
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"] == (
        "https://api.loganalytics.azure.com/v1/workspaces/workspace-under-test/query"
    )
    assert call["body"] == {"query": recording["query"], "timespan": timespan}
    assert call["auth"] == "Bearer token"

    table = recording["reply"]["tables"][0]
    assert columns == [c["name"] for c in table["columns"]]
    assert len(rows) == len(table["rows"])
    for raw_row, row in zip(table["rows"], rows, strict=True):
        assert list(row) == columns
        for value, column in zip(raw_row, columns, strict=False):
            assert row[column] == ("" if value is None else str(value))
    assert (columns, rows) == parse_azure_response(recording["reply"])


@pytest.mark.parametrize("path", RECORDINGS, ids=[p.stem for p in RECORDINGS])
def test_adapter_turns_the_real_reply_into_bounded_evidence(
    path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = load_recording(path)
    _serve_recording(monkeypatch, recording)
    backend = AzureLogAnalyticsBackend("ws", "token")
    request = KqlQueryRequest(query=recording["query"], limit_rows=MAX_AZURE_ROWS)

    result = AzureAdapter(backend).query(request)

    total = len(recording["reply"]["tables"][0]["rows"])
    assert result.total_rows_found == total
    assert len(result.rows) == min(total, MAX_AZURE_ROWS)
    assert result.truncated is (total > MAX_AZURE_ROWS)
    evidence = result.to_evidence()
    assert evidence.kind == "azure-log"
    assert evidence.query == f"kql: {recording['query']}"
    assert len(evidence.summary) <= MAX_EVIDENCE_SUMMARY_CHARS + len("…[truncated]")
    if total:
        assert evidence.summary.startswith(f"{total} row(s) matched; first: ")
    else:
        assert evidence.summary.startswith("No rows matched KQL query")
