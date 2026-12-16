# Recording a real Log Analytics reply (ROADMAP M4.5)

The Azure Monitor KQL reader (`src/sre_agent/adapters/azure.py`)
has only been tested against reply bodies written by hand. ROADMAP
M4.5 asks for a test against a reply that a **real** Log Analytics
workspace sent back, with anything private removed before it is
kept in this public repository.

The test and the redaction step are in the repository already:

- `tests/test_kql_recorded_reply.py` runs every recording in
  `tests/fixtures/log_analytics/` through the live backend
  (`AzureLogAnalyticsBackend`, with the recording handed over where
  the network reply would be) and the adapter. Until a recording
  exists it is skipped, with a note that M4.5 is still open.
- `python -m sre_agent.adapters.kql_recording` redacts a raw reply
  and writes the recording. It never signs in, never holds a token
  and never calls Azure. It refuses to write a file in which
  anything still looks private.

What is left is one capture, made with your own Azure sign-in.

## Before you start

- **Use a workspace in your own subscription.** A workspace you
  look after at work holds your employer's data, and this
  repository is public. The redaction removes ids, addresses and
  names in known columns, but it cannot recognise a private word
  inside free text.
- You need the Azure CLI (`az`), signed in with `az login`, and
  the Log Analytics Reader role (or more) on the workspace.
- The workspace id is the GUID on the workspace's Overview page.
  It goes into the request address only; it is not written into
  the recording.

## Capture and redact one reply

From the repository root, with the project installed
(`pip install -e ".[dev]"`):

```bash
WS="<workspace id>"
QUERY='Usage | where TimeGenerated > ago(1d) | summarize Records = count(), MB = sum(Quantity) by DataType | top 10 by MB'
BODY=$(python -c 'import json, sys; print(json.dumps({"query": sys.argv[1], "timespan": "P1D"}))' "$QUERY")

az rest --method post \
  --url "https://api.loganalytics.azure.com/v1/workspaces/$WS/query" \
  --resource "https://api.loganalytics.io" \
  --body "$BODY" \
| python -m sre_agent.adapters.kql_recording - \
    tests/fixtures/log_analytics/usage-by-data-type.json \
    --query "$QUERY" --timespan P1D
```

`az rest` asks the same query endpoint the agent's live backend
uses and prints the reply exactly as the service sent it. The pipe
hands it straight to the redaction step, so the raw reply is never
saved to disk. The `Usage` table is chosen because every workspace
that receives any data has it and it holds data volumes, not
people or machines. Any read query works; the reader refuses
management commands (the ones that start with a dot).

A reply with no rows is still a real reply, but a reply with rows
is the better test. If `Usage` is empty, `Heartbeat` (any machine
with the Azure Monitor agent) or `AzureActivity` (an activity log
diagnostic setting) are other small choices.

Do not use `az monitor log-analytics query` for this: it reshapes
the reply into a list of rows, which is not what the API sends, and
the redaction step refuses it.

## Check it, then keep it

1. **Read the file.** `tests/fixtures/log_analytics/usage-by-data-type.json`
   is short. The command prints what it replaced; look at any free
   text for names it could not know about.
2. **Run the test:**
   `pytest -q tests/test_kql_recorded_reply.py` should report 4
   passed and nothing skipped.
3. **Commit the recording** on a branch, tick M4.5 in `ROADMAP.md`,
   and open a pull request. CI runs the same test on every Python
   version and both operating systems.

## What the redaction does

Every string in every cell, and the query itself:

| Found | Becomes |
| --- | --- |
| GUIDs (subscription, tenant, agent and resource ids) | `00000000-0000-0000-0000-000000000001`, … |
| Azure resource ids | the same path, with `rg-1` and `name-1`, … |
| Email addresses | `user-1@example.com`, … |
| IP addresses | `192.0.2.1`, `2001:db8::1`, … (documentation ranges) |
| Secrets the tool layer knows (tokens, keys, passwords) | `[redacted]` |
| Whole values in machine, account and person columns (`Computer`, `_ResourceId`, `Caller`, `UserPrincipalName`, …) | `computer-1`, … |

The same value always gets the same stand-in within one recording.
Numbers, booleans, empty values, column names and column types are
kept: they are the shape the test checks. Anything else the service
sent besides the tables (query statistics, an error block) is
dropped.
