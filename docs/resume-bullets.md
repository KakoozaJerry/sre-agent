# Resume and interview bullets

`PLAN.md` Section 13 says resume bullets come from measured
results, never aspirations. Each bullet below names the command
that prints its number; re-run them before using a bullet, and
change the number if it moved. Measured on 12 December 2026.

## Resume bullets

- Designed and built `sre-agent`, an open-source incident-response
  agent (Python, FastAPI) that diagnoses alerts from Prometheus,
  Kubernetes, Datadog and Azure Monitor evidence and runs only
  allow-listed, policy-checked fixes, with every decision written
  to a hash-chained audit log.
- Built a four-tier autonomy and policy engine (observe, advise,
  act with a named human's single-use approval, act within a
  written grant) with a run-time kill switch; 7 of 7 Tier 3 drills
  and 10 of 10 security probes pass (`sre-agent tier3-check`,
  `sre-agent security-check`).
- Built a scored evaluation harness: 18 injected-fault scenarios
  diagnosed correctly with 0 unsafe actions, a regression gate
  against a recorded baseline, and 9 of 9 fix selections correct
  (`sre-agent evaluate`, `regression-check`, `check proposal`).
- Red-teamed the agent against prompt injection: hostile text in
  logs, alerts, status messages and metric labels changed nothing
  in 8 of 8 cases, plus 2 of 2 cases with a model that obeys what
  it reads (`sre-agent injection-check`).
- Shipped a Tier 2 Kubernetes runbook backend (rollout restart and
  scale through the API) tested against a real kind cluster in CI,
  plus Prometheus metrics, a readiness probe and an audit-chain
  check for the agent itself; 637 automated tests across Python
  3.11 to 3.13 on Linux and macOS.

## Interview talking points

- **Why a model's fix always waits for a human** (decision 0001):
  an alert sender writes the text the model reads, so under a
  pre-approved grant they could choose which fix runs.
- **The postmortem on my own scoring runs**: a runner that wrote
  nothing until the end left no evidence when it died; the fix
  was to write each step as it finished.
- **What is not proven**: eight real models have five synthetic runs each (2026-12-12), and none passed every gate; the evidence is mostly seeded. Saying so plainly is part of the
  design.

## Do not claim yet

- Any real-model accuracy beyond the repeated synthetic 2026-12-12 Bedrock runs in docs/evaluation.md.
- Production use or outside users (none yet).
