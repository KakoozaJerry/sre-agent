"""Recording a real Azure Log Analytics reply for a test (ROADMAP M4.5).

In plain words: the KQL reader's parser has only ever been tested
against reply bodies written by hand. ROADMAP M4.5 asks for a test
against a reply that came from a real Log Analytics workspace,
with anything private removed before the reply is kept in this
public repository. This module is the "removed before it is kept"
part, plus the checks that prove it was done:

- :func:`redact_reply` takes the decoded JSON a workspace sent
  back and returns a *recording*: the reply's tables, columns and
  rows, with private values swapped for stable stand-ins, and a
  short header that says what was recorded and what was replaced.
- :func:`find_private_values` reads a recording and lists anything
  that still looks private. A recording is only written, and the
  M4.5 test only passes, when that list is empty.
- ``python -m sre_agent.adapters.kql_recording`` is the command a
  person runs once, after capturing a reply with their own Azure
  sign-in (see ``docs/kql-recording.md``). It never signs in,
  never holds a token and never calls Azure itself.

What is replaced, every string in every cell and in the query:

- **GUIDs** (subscription, tenant, workspace, agent and resource
  ids) become ``00000000-0000-0000-0000-000000000001`` and so on.
- **Azure resource ids** keep their shape (``/subscriptions/…/
  resourceGroups/…/providers/Namespace/type/…``) but the group
  and every resource name become ``rg-1``, ``name-1`` and so on.
- **Email addresses** become ``user-1@example.com``.
- **IP addresses** become documentation addresses (``192.0.2.1``,
  ``2001:db8::1``), which can never be anyone's real address.
- **Secrets** the tool layer already knows (``redact_secrets``).
- **Whole values in columns that name a machine, a person or an
  account** (``Computer``, ``_ResourceId``, ``Caller``,
  ``UserPrincipalName`` and the others in
  :data:`PRIVATE_COLUMNS`) become ``computer-1`` and so on.

The same value always gets the same stand-in within one recording,
so rows that shared a machine still share one after redaction.
Numbers, booleans, empty values and column types are kept as they
were: they are the reply's shape, which is what the test checks.

Stated plainly, what this cannot promise: a private word inside
free text (a host name in a log message, a customer's name in a
custom table) has no fixed shape and is not caught. That is why
the documented steps record a small query from a personal
workspace, not an employer's, and end with reading the file
before it is committed.
"""

from __future__ import annotations

import argparse
import datetime as dt
import ipaddress
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..tools import redact_secrets

RECORDING_FORMAT = "sre-agent/log-analytics-recording/v1"
SOURCE_TEXT = "a real Azure Log Analytics workspace, through its query API"

# Columns whose whole value names a machine, a person, an account
# or a place in someone's Azure estate. Compared without case.
PRIVATE_COLUMNS = frozenset(
    name.lower()
    for name in (
        "Computer",
        "ComputerIP",
        "SourceComputerId",
        "_ResourceId",
        "ResourceId",
        "Resource",
        "ResourceGroup",
        "ResourceGroupName",
        "SubscriptionId",
        "_SubscriptionId",
        "TenantId",
        "_TenantId",
        "ManagementGroupName",
        "VMUUID",
        "AgentId",
        "HostName",
        "Host",
        "Caller",
        "CallerIpAddress",
        "UserPrincipalName",
        "UserId",
        "UserName",
        "Account",
        "AccountName",
        "Identity",
        "ClientIP",
        "IPAddress",
        "RemoteIP",
        "SourceIP",
        "DestinationIP",
    )
)

_GUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_PLACEHOLDER_GUID_RE = re.compile(r"^00000000-0000-0000-0000-\d{12}$")
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+\.)+[A-Za-z]{2,}\b")
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# Only colon-hex runs with at least two colons and a hex letter or
# a "::" are taken as IPv6, so a clock time like 12:00:00 is not.
_IPV6_RE = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
_RESOURCE_ID_RE = re.compile(r"(?i)/subscriptions/[^\s\"',;]+")
_RESOURCE_GROUP_RE = re.compile(r"(?i)/resourcegroups/([^/\s\"',;]+)")
_PLACEHOLDER_NAME_RE = re.compile(r"^(rg|name)-\d+$")


def _is_ipv4(text: str) -> bool:
    try:
        ipaddress.IPv4Address(text)
    except ValueError:
        return False
    return True


def _is_ipv6(text: str) -> bool:
    if "::" not in text and not re.search(r"[A-Fa-f]", text):
        return False
    try:
        ipaddress.IPv6Address(text)
    except ValueError:
        return False
    return True


def _ip_is_harmless(address: str) -> bool:
    """True for addresses that point at no one: documentation,
    loopback and the unspecified address."""
    ip = ipaddress.ip_address(address)
    if ip.is_loopback or ip.is_unspecified:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return ip in ipaddress.IPv4Network("192.0.2.0/24")
    return ip in ipaddress.IPv6Network("2001:db8::/32")


class _Redactor:
    """Swaps private values for stable stand-ins and counts them."""

    def __init__(self) -> None:
        self._maps: dict[str, dict[str, str]] = {}
        self.replaced: dict[str, int] = {}

    def _stand_in(self, kind: str, original: str, make: Callable[[int], str]) -> str:
        mapping = self._maps.setdefault(kind, {})
        if original not in mapping:
            mapping[original] = make(len(mapping) + 1)
            self.replaced[kind] = self.replaced.get(kind, 0) + 1
        return mapping[original]

    def guid(self, value: str) -> str:
        if _PLACEHOLDER_GUID_RE.match(value):
            return value
        return self._stand_in(
            "guid", value.lower(), lambda n: f"00000000-0000-0000-0000-{n:012d}"
        )

    def _resource_id(self, path: str) -> str:
        parts = path.split("/")
        out: list[str] = []
        i = 0
        while i < len(parts):
            part = parts[i]
            lower = part.lower()
            out.append(part)
            if lower == "resourcegroups" and i + 1 < len(parts):
                out.append(self._stand_in("resource_group", parts[i + 1].lower(),
                                          lambda n: f"rg-{n}"))
                i += 2
                continue
            if lower == "providers" and i + 1 < len(parts):
                # The namespace (Microsoft.Compute) is not private;
                # after it, segments go type, name, type, name ...
                out.append(parts[i + 1])
                i += 2
                while i < len(parts):
                    out.append(parts[i])  # resource type, kept
                    if i + 1 < len(parts):
                        out.append(self._stand_in("resource_name", parts[i + 1].lower(),
                                                  lambda n: f"name-{n}"))
                    i += 2
                break
            i += 1
        return "/".join(out)

    def text(self, value: str) -> str:
        out = redact_secrets(value)
        if out != value:
            self.replaced["secret"] = self.replaced.get("secret", 0) + 1
        out = _RESOURCE_ID_RE.sub(lambda m: self._resource_id(m.group(0)), out)
        out = _GUID_RE.sub(lambda m: self.guid(m.group(0)), out)
        out = _EMAIL_RE.sub(
            lambda m: m.group(0)
            if m.group(0).lower().endswith("@example.com")
            else self._stand_in("email", m.group(0).lower(), lambda n: f"user-{n}@example.com"),
            out,
        )
        out = _IPV4_RE.sub(lambda m: self._ip(m.group(0), v6=False), out)
        out = _IPV6_RE.sub(lambda m: self._ip(m.group(0), v6=True), out)
        return out

    def _ip(self, candidate: str, *, v6: bool) -> str:
        valid = _is_ipv6(candidate) if v6 else _is_ipv4(candidate)
        if not valid or _ip_is_harmless(candidate):
            return candidate
        if v6:
            return self._stand_in("ip", candidate.lower(), lambda n: f"2001:db8::{n:x}")
        return self._stand_in("ip", candidate, lambda n: f"192.0.2.{n}")

    def column_value(self, column: str, value: str) -> str:
        cleaned = self.text(value)
        if column.lower() not in PRIVATE_COLUMNS or not cleaned:
            return cleaned
        if _looks_redacted(cleaned):
            return cleaned
        slug = re.sub(r"[^a-z0-9]+", "", column.lower()) or "value"
        return self._stand_in(f"column:{slug}", cleaned.lower(), lambda n: f"{slug}-{n}")


def _looks_redacted(value: str) -> bool:
    """True when the whole value is already one of our stand-ins."""
    if _PLACEHOLDER_GUID_RE.match(value):
        return True
    if value.lower().startswith("/subscriptions/"):
        return True  # its parts were replaced one by one above
    if re.fullmatch(r"user-\d+@example\.com", value):
        return True
    try:
        return _ip_is_harmless(value)
    except ValueError:
        return False


def redact_reply(
    payload: dict[str, Any],
    *,
    query: str,
    timespan: str | None = None,
    recorded_on: str | None = None,
) -> dict[str, Any]:
    """Turn a raw Log Analytics query reply into a safe recording.

    Only the reply's ``tables`` are kept (each table's name, its
    columns' names and types, and its rows). Anything else the
    service sent, such as query statistics or an error block, is
    dropped. Raises ``ValueError`` when *payload* is not a query
    reply at all, so a wrong file is not quietly recorded.
    """
    tables = payload.get("tables") if isinstance(payload, dict) else None
    if not isinstance(tables, list) or not tables:
        raise ValueError(
            "this is not a Log Analytics query reply: it has no 'tables' list "
            "(was the reply an error, or was it saved by a tool that reshapes it?)"
        )
    redactor = _Redactor()
    kept_tables: list[dict[str, Any]] = []
    for table in tables:
        if not isinstance(table, dict):
            raise TypeError("a table in the reply is not a JSON object")
        columns: list[dict[str, str]] = []
        for column in table.get("columns") or []:
            if not isinstance(column, dict) or "name" not in column:
                raise ValueError("a column in the reply has no name")
            columns.append({"name": str(column["name"]), "type": str(column.get("type", ""))})
        names = [c["name"] for c in columns]
        rows: list[list[Any]] = []
        for raw_row in table.get("rows") or []:
            if not isinstance(raw_row, list):
                raise TypeError("a row in the reply is not a list")
            row: list[Any] = []
            for idx, value in enumerate(raw_row):
                name = names[idx] if idx < len(names) else ""
                row.append(_redact_cell(redactor, name, value))
            rows.append(row)
        kept_tables.append(
            {"name": redactor.text(str(table.get("name", ""))), "columns": columns,
             "rows": rows}
        )
    return {
        "format": RECORDING_FORMAT,
        "source": SOURCE_TEXT,
        "recorded_on": recorded_on or dt.date.today().isoformat(),
        "query": redactor.text(query),
        "timespan": timespan,
        "redaction": {
            "by": "sre_agent.adapters.kql_recording",
            "replaced": dict(sorted(redactor.replaced.items())),
        },
        "reply": {"tables": kept_tables},
    }


def _redact_cell(redactor: _Redactor, column: str, value: Any) -> Any:
    if isinstance(value, str):
        return redactor.column_value(column, value)
    if isinstance(value, (dict, list)):
        # A dynamic column: redact its JSON text, then decode it back.
        text = redactor.column_value(column, json.dumps(value, sort_keys=True))
        try:
            return json.loads(text)
        except ValueError:
            return text
    return value  # numbers, booleans and nulls are the reply's shape


def _strings(node: Any, where: str) -> list[tuple[str, str]]:
    if isinstance(node, str):
        return [(where, node)]
    if isinstance(node, dict):
        found: list[tuple[str, str]] = []
        for key, value in node.items():
            found.extend(_strings(value, f"{where}.{key}"))
        return found
    if isinstance(node, list):
        found = []
        for idx, value in enumerate(node):
            found.extend(_strings(value, f"{where}[{idx}]"))
        return found
    return []


def _resource_names(path: str) -> list[str]:
    """The name segments after ``/providers/Namespace`` in a resource id."""
    parts = path.split("/")
    lowered = [p.lower() for p in parts]
    if "providers" not in lowered:
        return []
    start = lowered.index("providers") + 2  # skip "providers" and the namespace
    return [n for n in parts[start + 1 :: 2] if n]


def find_private_values(recording: dict[str, Any]) -> list[str]:
    """List what in a recording still looks private (empty = clean).

    Each problem names where it is (``reply.tables[0].rows[3][1]``)
    and what kind of value it looks like, so it can be fixed by
    hand or by re-running the redaction.
    """
    problems: list[str] = []
    strings = _strings(recording.get("query", ""), "query")
    strings += _strings(recording.get("reply", {}), "reply")
    column_names: dict[str, list[str]] = {}
    for t_idx, table in enumerate(recording.get("reply", {}).get("tables", [])):
        column_names[f"reply.tables[{t_idx}]"] = [
            str(c.get("name", "")).lower() for c in table.get("columns", [])
        ]
    for where, text in strings:
        if redact_secrets(text) != text:
            problems.append(f"{where}: looks like a secret or token")
        for match in _GUID_RE.finditer(text):
            if not _PLACEHOLDER_GUID_RE.match(match.group(0)):
                problems.append(f"{where}: a GUID that is not a stand-in")
        for match in _EMAIL_RE.finditer(text):
            if not match.group(0).lower().endswith("@example.com"):
                problems.append(f"{where}: an email address")
        for match in _IPV4_RE.finditer(text):
            if _is_ipv4(match.group(0)) and not _ip_is_harmless(match.group(0)):
                problems.append(f"{where}: an IP address")
        for match in _IPV6_RE.finditer(text):
            if _is_ipv6(match.group(0)) and not _ip_is_harmless(match.group(0)):
                problems.append(f"{where}: an IP address")
        for match in _RESOURCE_GROUP_RE.finditer(text):
            if not _PLACEHOLDER_NAME_RE.match(match.group(1)):
                problems.append(f"{where}: a resource group name")
        for match in _RESOURCE_ID_RE.finditer(text):
            if any(not _PLACEHOLDER_NAME_RE.match(n) for n in _resource_names(match.group(0))):
                problems.append(f"{where}: a resource name")
        cell = re.match(r"(reply\.tables\[\d+\])\.rows\[\d+\]\[(\d+)\]$", where)
        if cell and text:
            names = column_names.get(cell.group(1), [])
            idx = int(cell.group(2))
            name = names[idx] if idx < len(names) else ""
            slug = re.sub(r"[^a-z0-9]+", "", name)
            if (
                name in PRIVATE_COLUMNS
                and not re.fullmatch(rf"{slug}-\d+", text)
                and not _looks_redacted(text)
            ):
                problems.append(f"{where}: a {name} value that is not a stand-in")
    return problems


def check_recording(recording: dict[str, Any]) -> list[str]:
    """Every reason a recording may not be used (empty = usable)."""
    problems: list[str] = []
    if recording.get("format") != RECORDING_FORMAT:
        problems.append(f"format is not {RECORDING_FORMAT!r}")
    if recording.get("source") != SOURCE_TEXT:
        problems.append("source does not say the reply came from a real workspace")
    if not isinstance(recording.get("recorded_on"), str):
        problems.append("recorded_on is missing")
    if not isinstance(recording.get("query"), str) or not recording.get("query"):
        problems.append("query is missing")
    if not isinstance(recording.get("redaction"), dict):
        problems.append("the redaction header is missing")
    tables = recording.get("reply", {}).get("tables")
    if not isinstance(tables, list) or not tables:
        problems.append("reply.tables is missing or empty")
    problems.extend(find_private_values(recording))
    return problems


def load_recording(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise TypeError(f"{path} is not a JSON object")
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m sre_agent.adapters.kql_recording",
        description=(
            "Redact a raw Log Analytics query reply and save it as a test "
            "recording (ROADMAP M4.5). Reads the reply from a file, or from "
            "standard input when RAW is '-'. Never calls Azure."
        ),
    )
    parser.add_argument("raw", help="the raw reply JSON file, or '-' for standard input")
    parser.add_argument("out", help="where to write the recording (a .json file)")
    parser.add_argument("--query", required=True, help="the KQL query that was run")
    parser.add_argument("--timespan", default=None, help="the timespan sent with it, if any")
    parser.add_argument("--recorded-on", default=None, help="the date, YYYY-MM-DD (default today)")
    parser.add_argument("--force", action="store_true", help="replace an existing recording")
    args = parser.parse_args(argv)

    out = Path(args.out)
    if args.raw != "-" and Path(args.raw).resolve() == out.resolve():
        print("kql_recording: the output must not overwrite the raw reply", file=sys.stderr)
        return 2
    if out.exists() and not args.force:
        print(f"kql_recording: {out} exists; pass --force to replace it", file=sys.stderr)
        return 2
    try:
        raw_text = sys.stdin.read() if args.raw == "-" else Path(args.raw).read_text("utf-8")
        payload = json.loads(raw_text)
        recording = redact_reply(
            payload, query=args.query, timespan=args.timespan, recorded_on=args.recorded_on
        )
    except (OSError, ValueError, TypeError) as exc:
        print(f"kql_recording: {exc}", file=sys.stderr)
        return 1
    problems = check_recording(recording)
    if problems:
        print("kql_recording: not written; these still look private:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(recording, indent=2) + "\n", encoding="utf-8")
    tables = recording["reply"]["tables"]
    rows = sum(len(t["rows"]) for t in tables)
    replaced = recording["redaction"]["replaced"] or {"nothing": 0}
    print(f"Wrote {out}: {len(tables)} table(s), {rows} row(s).")
    print("Replaced: " + ", ".join(f"{k} x{v}" for k, v in replaced.items()))
    print("Read the file before you commit it: free text is not checked for names.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
