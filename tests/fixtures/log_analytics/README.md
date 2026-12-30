# Recorded Log Analytics replies (ROADMAP M4.5)

Each `.json` file here is a reply that a **real** Azure Log
Analytics workspace sent back, captured and redacted with the steps
in [`docs/kql-recording.md`](../../../docs/kql-recording.md).
`tests/test_kql_recorded_reply.py` runs every one of them through
the KQL reader.

Do not put hand-written sample bodies here, even ones copied from
Microsoft's documentation: those are what the other Azure tests
already use, and M4.5 counts only a real reply.
