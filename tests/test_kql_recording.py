"""The redaction step for recorded Log Analytics replies (ROADMAP M4.5).

These tests use small replies written here on purpose, with
made-up private values, to prove the redaction and its check work.
They are not recordings and do not count toward M4.5: the real
recordings live in ``tests/fixtures/log_analytics/`` and are
tested by ``test_kql_recorded_reply.py``.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest

from sre_agent.adapters.azure import parse_azure_response
from sre_agent.adapters.kql_recording import (
    RECORDING_FORMAT,
    check_recording,
    find_private_values,
    main,
    redact_reply,
)

SUB = "3f2a9c1e-7b4d-4e8a-9c2f-1a2b3c4d5e6f"
TENANT = "9e8d7c6b-5a4f-4e3d-8c2b-1a0f9e8d7c6b"
RESOURCE = (
    f"/subscriptions/{SUB}/resourceGroups/Payments-Prod-RG/providers/"
    "Microsoft.Compute/virtualMachines/pay-vm-01"
)
JWT = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4eXoxMjM0NSJ9.c2lnbmF0dXJlMTIzNDU2"


def _reply() -> dict[str, Any]:
    return {
        "tables": [
            {
                "name": "PrimaryResult",
                "columns": [
                    {"name": "TimeGenerated", "type": "datetime"},
                    {"name": "Computer", "type": "string"},
                    {"name": "_ResourceId", "type": "string"},
                    {"name": "TenantId", "type": "string"},
                    {"name": "Message", "type": "string"},
                    {"name": "Count", "type": "long"},
                    {"name": "Healthy", "type": "bool"},
                    {"name": "Props", "type": "dynamic"},
                ],
                "rows": [
                    [
                        "2026-12-16T17:28:47.123Z",
                        "pay-vm-01.corp.example.net",
                        RESOURCE,
                        TENANT,
                        f"login by jane.doe@contoso.com from 203.0.113.77 token={JWT}",
                        3,
                        True,
                        {"ip": "10.1.2.3", "sub": SUB},
                    ],
                    [
                        "2026-12-16T17:29:00Z",
                        "pay-vm-01.corp.example.net",
                        RESOURCE.lower(),
                        TENANT,
                        "probe from fe80::1ff:fe23:4567:890a ok",
                        None,
                        False,
                        None,
                    ],
                ],
            }
        ],
        "statistics": {"query": {"executionTime": 0.12}},
        "render": {"visualization": "table"},
    }


def _record(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    return redact_reply(
        payload if payload is not None else _reply(),
        query=f'Heartbeat | where _ResourceId == "{RESOURCE}"',
        timespan="PT1H",
        recorded_on="2026-12-16",
    )


def test_the_header_says_what_was_recorded_and_replaced() -> None:
    recording = _record()
    assert recording["format"] == RECORDING_FORMAT
    assert recording["recorded_on"] == "2026-12-16"
    assert recording["timespan"] == "PT1H"
    replaced = recording["redaction"]["replaced"]
    assert replaced["guid"] == 2
    assert replaced["email"] == 1
    assert replaced["ip"] == 3
    assert replaced["secret"] >= 1
    assert replaced["resource_group"] == 1
    assert replaced["resource_name"] == 1


def test_private_values_are_replaced_with_stable_stand_ins() -> None:
    recording = _record()
    text = json.dumps(recording)
    for private in (SUB, TENANT, "Payments-Prod-RG", "pay-vm-01", "jane.doe", "contoso",
                    "203.0.113.77", "10.1.2.3", "fe80::1ff", JWT):
        assert private.lower() not in text.lower(), private
    rows = recording["reply"]["tables"][0]["rows"]
    # The same machine and resource keep the same stand-in in both rows,
    # whatever the case of the original.
    assert rows[0][1] == rows[1][1] == "computer-1"
    assert rows[0][2] == rows[1][2].replace("resourcegroups", "resourceGroups").replace(
        "microsoft.compute/virtualmachines", "Microsoft.Compute/virtualMachines"
    )
    assert rows[0][2] == (
        "/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/rg-1/"
        "providers/Microsoft.Compute/virtualMachines/name-1"
    )
    assert rows[0][3] == "00000000-0000-0000-0000-000000000002"
    assert "user-1@example.com" in rows[0][4] and "192.0.2.1" in rows[0][4]
    assert "2001:db8::" in rows[1][4]
    # The query is cleaned the same way and agrees with the rows.
    assert rows[0][2] in recording["query"]


def test_the_reply_shape_is_kept_and_extras_are_dropped() -> None:
    recording = _record()
    reply = recording["reply"]
    assert set(reply) == {"tables"}
    original_columns, original_rows = parse_azure_response(_reply())
    columns, rows = parse_azure_response(reply)
    assert columns == original_columns
    assert len(rows) == len(original_rows)
    raw = reply["tables"][0]["rows"]
    assert raw[0][0] == "2026-12-16T17:28:47.123Z"  # times are not addresses
    assert raw[0][5] == 3 and raw[1][5] is None
    assert raw[0][6] is True and raw[1][6] is False
    assert raw[0][7] == {"ip": "192.0.2.2", "sub": "00000000-0000-0000-0000-000000000001"}
    assert reply["tables"][0]["columns"][7] == {"name": "Props", "type": "dynamic"}


def test_a_clean_recording_passes_the_check() -> None:
    assert check_recording(_record()) == []


@pytest.mark.parametrize(
    "leftover, kind",
    [
        (SUB, "GUID"),
        ("ops@contoso.com", "email"),
        ("198.51.100.20", "IP address"),
        ("2a01:110::10", "IP address"),
        ("/subscriptions/x/resourceGroups/Finance-RG", "resource group"),
        ("/subscriptions/x/resourceGroups/rg-1/providers/Microsoft.Web/sites/shop", "resource name"),
        (f"Bearer {JWT}", "secret"),
    ],
)
def test_the_check_finds_what_redaction_would_have_caught(leftover: str, kind: str) -> None:
    recording = _record()
    recording["reply"]["tables"][0]["rows"][0][4] = f"note: {leftover}"
    problems = find_private_values(recording)
    assert problems
    assert all(p.startswith("reply.tables[0].rows[0][4]") for p in problems)
    assert any(kind in p for p in problems)


def test_the_check_finds_a_private_column_left_as_it_was() -> None:
    recording = _record()
    recording["reply"]["tables"][0]["rows"][1][1] = "build-agent-7"
    assert find_private_values(recording) == [
        "reply.tables[0].rows[1][1]: a computer value that is not a stand-in"
    ]


def test_the_check_refuses_a_recording_without_its_header() -> None:
    recording = _record()
    del recording["source"]
    recording["format"] = "something-else"
    problems = check_recording(recording)
    assert any("format" in p for p in problems)
    assert any("real workspace" in p for p in problems)


@pytest.mark.parametrize(
    "payload",
    [{}, {"tables": []}, {"error": {"code": "BadArgumentError"}}, [{"TimeGenerated": "x"}]],
)
def test_a_payload_that_is_not_a_query_reply_is_refused(payload: Any) -> None:
    with pytest.raises(ValueError, match="not a Log Analytics query reply"):
        redact_reply(payload, query="Heartbeat")


def test_harmless_values_are_left_alone() -> None:
    payload = {
        "tables": [
            {
                "name": "PrimaryResult",
                "columns": [{"name": "Message", "type": "string"},
                            {"name": "Version", "type": "string"}],
                "rows": [["listening on 127.0.0.1 and ::1 at 12:00:00", "1.2.3.4567"]],
            }
        ]
    }
    recording = redact_reply(payload, query="print 1", recorded_on="2026-12-16")
    assert recording["reply"] == payload
    assert recording["redaction"]["replaced"] == {}
    assert check_recording(recording) == []


# --- the command ---------------------------------------------------------


def test_the_command_writes_a_clean_recording(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps(_reply()))
    out = tmp_path / "fixtures" / "heartbeat.json"
    code = main([str(raw), str(out), "--query", "Heartbeat | take 2",
                 "--timespan", "PT1H", "--recorded-on", "2026-12-16"])
    assert code == 0
    written = json.loads(out.read_text())
    assert check_recording(written) == []
    assert written["query"] == "Heartbeat | take 2"
    stdout = capsys.readouterr().out
    assert "2 row(s)" in stdout and "Read the file before you commit it" in stdout


def test_the_command_reads_standard_input(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_reply())))
    out = tmp_path / "usage.json"
    assert main(["-", str(out), "--query", "Usage | take 2"]) == 0
    assert json.loads(out.read_text())["reply"]["tables"][0]["name"] == "PrimaryResult"


def test_the_command_will_not_overwrite_without_force(tmp_path: Path) -> None:
    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps(_reply()))
    out = tmp_path / "r.json"
    out.write_text("{}")
    assert main([str(raw), str(out), "--query", "Heartbeat"]) == 2
    assert out.read_text() == "{}"
    assert main([str(raw), str(out), "--query", "Heartbeat", "--force"]) == 0
    assert main([str(raw), str(raw), "--query", "Heartbeat", "--force"]) == 2


def test_the_command_writes_nothing_for_a_wrong_file(tmp_path: Path, capsys) -> None:  # type: ignore[no-untyped-def]
    raw = tmp_path / "raw.json"
    raw.write_text(json.dumps([{"TimeGenerated": "x"}]))  # az monitor's reshaped output
    out = tmp_path / "r.json"
    assert main([str(raw), str(out), "--query", "Heartbeat"]) == 1
    assert not out.exists()
    assert "not a Log Analytics query reply" in capsys.readouterr().err
