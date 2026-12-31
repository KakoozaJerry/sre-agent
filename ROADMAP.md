# sre-agent roadmap

This is the working roadmap from 12 December 2026 on. It is
short on purpose: one line per item, a checkbox, and what
"done" means. The daily review works through it top to bottom.

`PLAN.md` keeps the vision, the safety model and the history
of Phases 0–12. It is not the place for new work items.

## Where the project stands (12 December 2026)

- **Shipped:** v0.2.0 (12 November 2026) on PyPI as
  `sre-agent-cli`, the hosted demo on Render, and Phases 0–11.
  Phase 12 is done: real-model scores, single and repeated,
  were published on 12 December 2026 (M4.9).
- **Health measured 12 December 2026** (base `ca0a509`, with
  the Phase 12 table test): 724 tests pass, 3 skipped, ruff and
  mypy clean, evaluate 18 of 18, regression PASS, injection 8
  of 8 plus 2 of 2 model-path cases, Tier 3 drills 7 of 7,
  security probes 10 of 10, proposal selection 9 of 9, 0 unsafe
  actions.
- **Unreleased:** eight review PRs (#9–#17, about 60 fixes,
  several of them security fixes) are on `main` but not in any
  release. `pip install sre-agent-cli` still gets 0.2.0.
- **Open review notes:** about 15 notes from PRs #9–#17 are
  still open. The most serious one is M1.1 below.
- **Repository hygiene:** `PLAN.md` is 1.6 MB and
  `docs/progress.md` is 1.2 MB, mostly hourly "verification
  pass" entries. One roadmap line in `PLAN.md` is about 230 KB.
  Eight old `claude/sre-review-*` branches have no open PR.

## How the daily review uses this file

1. Read this file and pick the **first unchecked item** whose
   "needs" are met. Skip an item marked *(Abraham)*: that step
   is his.
2. Re-check the item against `main` first. If it is already
   fixed, tick it with the commit that fixed it and pick the
   next one.
3. Do the item on a branch named `claude/roadmap-<item id>`,
   with a regression test that fails before the fix.
4. Run every gate: `pytest`, `ruff check src tests`, `mypy src`,
   and the five scored checks (`sre-agent evaluate`,
   `regression-check`, `injection-check`, `tier3-check`,
   `security-check`).
5. Open one draft PR that ticks the item in this file. Abraham
   merges. Nothing merges itself.
6. Write nothing else: no verification-only commits, no hourly
   or daily log entries in `PLAN.md`. The PR body is the record.
   A day with nothing to change produces no commit.

## Milestones, in order

### M0: Clean house (start here)

- [x] **M0.1** Fill `CHANGELOG.md` [Unreleased] from PRs #9–#17,
  grouped as Fixed and Security. Done when every merged review
  PR is listed in one line or more.
- [x] **M0.2** Compact `PLAN.md`: replace Section 16 (progress
  log) with a link to its full text in the git history (commit
  8a82e3c), and cut each roadmap line back to its first
  sentence. Done when `PLAN.md` is under 60 KB and
  `tests/test_docs.py` still passes. (1.6 MB → 47 KB.)
- [x] **M0.3** Same for `docs/progress.md`: fold the repeated
  "verification pass" entries into one line per day, with the
  full text linked in the git history. (1.2 MB → 254 KB: 515
  entries folded; the 126 entries that record real changes are
  kept whole, which is why it stays above the 150 KB first
  guess.)
- [x] **M0.4** Point the README "Documents" map and
  `CONTRIBUTING.md` at this file as the roadmap.
- [ ] **M0.5** *(Abraham)* Delete the eight old
  `claude/sre-review-*` branches on GitHub (none has an open
  PR; listed in PR #17's note 5).

### M1: Safety of automated fixes (close the open review notes)

- [x] **M1.1** A model-originated proposal always needs a named
  human, even under a Tier 3 grant. Today `submit_model_proposal`
  runs an ALLOW decision straight away, so alert text that
  steers the model can choose which allow-listed runbook runs
  (PR #9, High note 1). Done when a test shows a Tier 3 ALLOW
  from the model channel becomes a pending approval.
- [x] **M1.2** Fence untrusted text in model prompts: send the
  alert title inside clear delimiters (or leave it out), and
  give the proposer hypothesis ids instead of the model's own
  diagnosis prose. Fix the `model_backend.py` docstring that
  says alert text cannot add an instruction. Add alert-title
  cases to the injection suite that go through the model path.
  Done 12 December 2026: the title is fenced on one line, the
  proposer gets hypothesis ids with the evidence behind each, and
  two model-path cases are scored beside the eight telemetry
  cases.
- [x] **M1.3** Replace the server-wide `action_lock` with a
  per-incident lock, keeping PR #17's one-fix-per-incident
  guarantee (PR #17 note 1). The runbook executor now serialises
  runs itself, so two incidents on one workload cannot lose a
  change.
- [x] **M1.4** Add `ApprovalDenied(ApprovalError)` for policy
  denials and pick 403 by type, not by matching message text
  (PR #14 note 3, #15 note 5, #17 note 3).
- [x] **M1.5** Use one clock: `_pending_view` reads
  `approvals._utcnow()` like the approve route (PR #17 note 4).
- [x] **M1.6** Prune decided and expired entries from `pendings`,
  `decisions` and `diagnose_locks`, and drop an incident's lock
  when it resolves (PR #12 note 5, #15 note 4, #17 note 2).
- [x] **M1.7** One recovered instance must not resolve a whole
  grouped incident: drop only that fingerprint, and resolve when
  none is left (PR #15 note 1).
- [x] **M1.8** Make the "no shell" security probe an AST scan of
  imports and calls, so `from os import system`, `os.exec*`,
  `os.spawn*` and `pty` are caught (PR #15 note 7).
- [x] **M1.9** The proposal selector ignores keywords inside the
  service name (`deadlock-monitor`) (PR #15 note 8).
- [x] **M1.10** Redact a URL password that contains `@`
  (`amqp://u:p@ss@host`) (PR #15 note 10).
- [x] **M1.11** Decide whether the model sees the alert's own
  evidence record, then make the code and the `BackendContext`
  docstring agree (PR #15 note 9). Decided: it does not; the
  model sees the alert only as the fenced title.

### M2: Release v0.3.0

- [x] **M2.1** Release notes `docs/v0.3.0-walkthrough.md` with
  the scores measured on release day. Needs M0.1 and M1.1–M1.2.
  *Done: scores measured 12 December 2026 on the prepared
  release; rerun the checks on the tag if it is published
  later.*
- [x] **M2.2** Bump the version, re-record the regression
  baseline on purpose, regenerate the evaluation page block.
  *Done: 0.3.0, baseline 18 of 18 recorded 2026-12-12, page
  block regenerated.*
- [x] **M2.3** *(Abraham)* Publish the GitHub release and tag;
  `publish.yml` then ships PyPI and GHCR. Read back
  `pip index versions sre-agent-cli` afterwards.
  *Done: the v0.3.0 GitHub release and tag were read back on
  13–14 December 2026 (tag at beaed5e, GHCR demo tags 0.3.0),
  and `pip index versions sre-agent-cli` showed 0.3.0 on
  14 December 2026 and again on 30 December 2026, when the
  0.3.0 wheel was downloaded and checked.*

### M3: The agent observes itself

- [x] **M3.1** A `/metrics` endpoint (Prometheus text format, no
  new dependency): incidents by state, diagnoses, escalations,
  policy decisions by outcome, approvals by outcome.
- [x] **M3.2** A time-to-diagnosis histogram, so Section 9's
  "median under 2 minutes" target is measured, not assumed.
- [x] **M3.3** Run diagnosis off the webhook request (a small
  worker queue), so a slow model backend cannot make
  Alertmanager time out and retry (PR #12 note 6). Opt-in
  (`SRE_AGENT_BACKGROUND_DIAGNOSIS=1`), so the webhook's answer
  stays the same for anyone who reads the diagnosis from it.
- [x] **M3.4** A `/ready` endpoint and an audit-chain check at
  startup that logs (never hides) a broken chain.
- [x] **M3.5** Add the demo's own agent dashboard to the Compose
  Prometheus, scraping M3.1. Done as four recording rules
  (`demo/prometheus/agent.yml`) for the Prometheus graph page;
  the Compose stack has not been started with them yet.

### M4: Proof beyond seeded data

- [x] **M4.1** *(Abraham)* Choose the real-model path: rerun
  Gemini on the free tier after the midnight PT reset, or a
  paid key. *Settled differently on 12 December 2026: the
  Amazon Bedrock path (M4.8, M4.9) was used instead, with
  single and repeated scores in `docs/evaluation.md`.*
- [x] **M4.2** Make the scoring runner write partial results
  as it goes, so a run that dies (16 November) leaves evidence.
  *Done: `score_backend(..., partial_path=...)` appends one JSON
  line per finished step (scores and ids only).*
- [x] **M4.3** A kind-cluster job in CI that runs the Kubernetes
  read adapter against real pods. *Done: the `kind` job in
  `ci.yml` runs `tests/test_kind_cluster.py`; 3 passed on its
  first run (PR #22).*
- [x] **M4.4** A Kubernetes runbook backend (restart and scale,
  Tier 2 only) tested in that kind job. *Done:
  `kubernetes_runbooks.py`, tested against a fake API server and
  in the kind job (real scale and rollout restart).*
- [ ] **M4.5** An Azure Monitor KQL test against a recorded real
  workspace reply. Sample bodies built from Microsoft's
  documentation do not count: the reply must come from a real
  workspace, with anything private removed before it is kept.
  *In progress (16 December 2026): the test
  (`tests/test_kql_recorded_reply.py`), the redaction step
  (`python -m sre_agent.adapters.kql_recording`) and the capture
  steps (`docs/kql-recording.md`) are in. The test is skipped
  until Abraham records one reply from a workspace of his own.*
- [x] **M4.6** Start `docs/decisions/` and `docs/postmortems/`,
  which `PLAN.md` Sections 10 and 11 promise and which do not
  exist yet. First decision note: why model proposals always
  need a human (M1.1). *Done: both folders have an index;
  decision 0001 and the first postmortem (the November scoring
  runs).*
- [x] **M4.7** An AWS test lab: one EC2 instance with k3s, the
  checkout service, Prometheus, Alertmanager and the agent, five
  injectable faults, a budget alarm and auto-stop, set up and torn
  down with Terraform. *Done: `lab/aws/`, about $0.03 an hour on
  t3.small (us-west-2 prices read 12 December 2026); its Terraform
  and Kubernetes manifests are checked in CI. Not yet run in a real
  AWS account.*
- [x] **M4.8** An Amazon Bedrock model client (`ModelClient` over
  the Bedrock Runtime Converse API), opt-in like every model
  backend, so a real model can be scored without a separate
  provider account. Part of M4.1's choice. *Done:
  `bedrock_client.py` and `sre-agent check bedrock`: boto3 as the
  `bedrock` extra, throttling retried with backoff, token counts
  written to the partial-results file. Tested against a fake
  Bedrock only; no real model has been called.*
- [x] **M4.9** Score real models on Bedrock and publish the
  results: the same scenario suite per model, repeated runs, the
  partial-results file kept, and each model's score next to its
  measured token cost, so anyone can rerun the benchmark and check
  the numbers. *Done 12 December 2026: eight models, five runs each,
  through the in-repo scorer at `c5689bb`; 40 synthetic runs,
  960 calls, 0 unsafe actions, estimated $0.53129488. Scores,
  token costs and limits are in `docs/evaluation.md`; sanitized
  per-run and partial records are in
  `evaluation/bedrock-2026-12-12/`. No model passed every gate.*
  A serverless Lambda harness to rerun it from, with a $10 Bedrock
  budget and kill switch, is in `lab/aws-serverless/` (not run yet).
- [x] **M4.10** Azure Monitor alert intake: a webhook that reads
  Azure Monitor's common alert schema, so an Azure alert rule can
  open, add to and resolve an incident like an Alertmanager alert.
  *Done: `POST /webhooks/azure-monitor` and
  `normalize_azure_monitor`, with the same caps, redaction and
  dedupe as the other webhooks, a 256 KB body cap, and Azure's
  "Secure Webhook" sign-in: the Microsoft Entra ID token is checked
  (signature against the tenant's keys, issuer, audience, expiry,
  app role, calling app), in the commercial cloud or Azure
  Government, with no token in the webhook address. Tested on
  sample bodies built from Microsoft's documentation (metric, log
  search, activity log) and on tokens the tests sign themselves;
  not yet with an alert or token from a real Azure action group.*

### M5: Show the work

- [x] **M5.1** A two-page case study: the problem, the safety
  model, the review loop and the measured scores. *Done:
  `docs/case-study.md`.*
- [x] **M5.2** Refresh the white paper and the terminal
  recording after v0.3.0. *Done 30 December 2026: the white
  paper in `docs/whitepaper.pdf` is the v0.3.0 paper (release
  covered v0.3.0, release-day scores, later Bedrock scores
  kept separate), and the terminal recording was regenerated
  with the approval step as it works now — an approver token
  in the `X-SRE-Agent-Approver-Token` header, set through
  `SRE_AGENT_APPROVER_TOKENS` — instead of a name typed into
  the request body.*
- [x] **M5.3** Resume and interview bullets taken only from
  measured numbers (`PLAN.md` Section 13). *Done:
  `docs/resume-bullets.md`, each bullet with the command that
  prints its number.*

### M6: Close the open security findings

- [x] **M6.1** Keep finding F-07's boundary in code, not only in
  writing. `FileLogsBackend` read any path its caller named, all
  of it at once, and would fill memory on `/dev/zero` or hang on
  a named pipe. Done when a caller can pin it to one folder and a
  path out of it (`..` or a link) is refused when built and on
  every read; only a plain file is read, without blocking; at
  most the newest 4 MiB and 20,000 lines are read; bad UTF-8 is
  replaced, not fatal; and F-07's status says what changed and
  what remains. Needs nothing from Abraham. *Done 21 December
  2026: `allowed_dir`, `max_bytes` and `LogFileRefused` in
  `tools.py`, 17 tests in `tests/test_roadmap_m6.py`, F-07 marked
  improved (the pin is opt-in) in `docs/security-review.md` and
  `security_review/findings.py`.*
