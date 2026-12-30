# Changelog

Every notable change to `sre-agent`, newest first. The format
follows the usual "Keep a Changelog" shape, in plain words:
what was added, what changed, what was fixed, and — under
Security — what was hardened, with anything that was improved
but not finished stated as exactly that.

The scores named in each release were measured on the release
day by the check commands in the release notes
([docs/v0.2.0-walkthrough.md](docs/v0.2.0-walkthrough.md) for
the current release). Nothing is listed here that the tests or
the scored suites did not verify.

## [Unreleased]

### Added

- **A test of the KQL reader against a recorded real reply**
  (ROADMAP M4.5, not finished): `tests/test_kql_recorded_reply.py`
  runs every reply in `tests/fixtures/log_analytics/` through the
  live Log Analytics backend and the adapter, and
  `python -m sre_agent.adapters.kql_recording` redacts a raw reply
  (GUIDs, resource ids, emails, IP addresses, known secrets and
  machine or account columns) and refuses to write one that still
  looks private. No real reply is recorded yet, so the test is
  skipped; `docs/kql-recording.md` gives the one capture step.
- **Azure Monitor alert intake** (ROADMAP M4.10):
  `POST /webhooks/azure-monitor` reads one alert in Azure
  Monitor's common alert schema, the body an Azure action group's
  webhook sends with the common schema turned on. Metric, log
  search and activity log alerts open, add to and (for "Resolved")
  close incidents like Alertmanager alerts. The target comes from
  the alert's custom properties (`service`, `namespace`,
  `environment`) or else from the first target resource's name and
  resource group; Sev0 to Sev4 become critical, error, warning,
  info and verbose. Bodies over 256 KB get a 413, malformed ones a
  422 that does not repeat the input. The webhook signs Azure in
  with Azure's "Secure Webhook" action: it checks the Microsoft
  Entra ID token (signature against the tenant's published keys,
  issuer, audience, expiry, the `ActionGroupsSecureWebhook` app
  role and the calling app), for the commercial cloud or Azure
  Government, set with `SRE_AGENT_AZURE_*` variables and the new
  `azure` extra (PyJWT). No secret goes in the webhook address. A
  bad token gets a 401, unreachable signing keys a 503. Tested on
  sample bodies built from Microsoft's documentation, in
  `tests/fixtures/azure_monitor/`, and on tokens the tests sign
  with their own keys; not yet with an alert or token from a real
  Azure action group. The operator guide gives the one-time Azure
  setup.

- **A serverless Bedrock scoring lab** (`lab/aws-serverless/`):
  Terraform for one Lambda function (Python 3.13, arm64, 256 MB,
  60 s, concurrency 2) in front of two Amazon Nova models through
  US inference profiles. It refuses other models and prompts over
  12,000 characters, caps replies at 700 tokens, logs token counts
  only (14 days), can keep counts and scores in a private,
  encrypted, 90-day S3 bucket (off by default), and comes with a
  $10 Bedrock-only budget whose action denies Bedrock to the
  function at 100%. `sre-agent check bedrock --lambda NAME` scores
  a model through it. About $0.003 per Nova Lite run and $0.025 per
  Nova 2 Lite run, from the tokens measured in the published
  12 December 2026 runs; nothing when idle. CI checks its Terraform with fmt and validate; tests
  use fake AWS clients only. Not run in a real AWS account yet.
- **34 more Bedrock models scored once each**: 45 models
  attempted on 12 December 2026, 34 completed 24 synthetic
  calls each with 0 unsafe actions, and 11 not scored (3 with
  every call failed, 7 blocked at the smoke call, 1 incomplete
  under throttling). Single runs only, so no ranking and no
  recommendation; sanitized records are in
  `evaluation/bedrock-2026-12-12/batch45-summary.json` and
  `batch45-partials.jsonl`.
- **Repeated Bedrock model scores** (ROADMAP M4.9): eight
  models, five synthetic runs each, 960 calls and 0 unsafe
  actions, with sanitized per-run and partial records in
  `evaluation/bedrock-2026-12-12/`. No model passed every gate.

- **An architecture diagram of the agent** (`docs/diagram/`, PNG,
  SVG and draw.io): the seven layers an alert passes through
  (inputs, the front door, diagnosis, model backends, safety and
  approval, actions, outputs), the quality gates and where the
  agent runs, with every part named as it is in the code.
  `docs/architecture.md` is rewritten around it, replacing the
  pre-build design that named modules which no longer exist.
- **An Amazon Bedrock model client** (`bedrock_client.py`, ROADMAP
  M4.8): a `ModelClient` over the Bedrock Runtime Converse API,
  opt-in, using boto3's usual credential chain, with throttling
  retried under exponential backoff and each call's token counts
  recorded. `sre-agent check bedrock --model-id ID --region REGION`
  scores one model on the chaos suite, the regression gate and the
  injection set, writes every step and every call's token counts
  to a JSON-lines file as it goes, and prints the cost at the
  prices you pass. boto3 is the new `bedrock` extra:
  `pip install "sre-agent-cli[bedrock]"`. Tested against a fake
  Bedrock only. Real-model repeat scores are recorded above (M4.9).

- An AWS test lab in `lab/aws/`: Terraform for one EC2 instance
  (no inbound ports, Session Manager access, IMDSv2, budget alarm,
  auto-stop) running k3s, the checkout service, Prometheus,
  Alertmanager and the agent, with five faults to inject and the
  diagnosis each one should get. The agent stays diagnose-only
  until the operator turns fixes on. Tested in
  `tests/test_lab_aws.py`; not yet run in a real AWS account.
- An architecture diagram of the AWS test lab in
  `lab/aws/diagram/` (PNG, SVG and draw.io), drawn with the official
  AWS Architecture Icons and shown in `lab/aws/README.md`.

### Security

- **The log-file backend keeps finding F-07's boundary in code**
  (ROADMAP M6.1). `FileLogsBackend` takes an optional
  `allowed_dir`: the file must sit inside it once `..` and links
  are followed, checked when the backend is built and on every
  read. It reads only a plain file, opened without following a
  final link and without blocking, so `/dev/zero` or a named pipe
  is refused with `LogFileRefused` instead of filling memory or
  hanging. It reads at most the newest 4 MiB and 20,000 lines, and
  bad UTF-8 no longer stops the read. F-07 is improved, not
  closed: the folder pin is opt-in.

## [0.3.0] — 2026-12-12

Prepared on 12 December 2026; the release is published when the
maintainer creates the GitHub release (ROADMAP M2.3). The agent
now watches itself, a language model's fix always waits for a
human, the first real-cluster backend ships (Tier 2 only), and
the scored scenario suite grew from 5 to 18. Release notes and
release-day scores: [docs/v0.3.0-walkthrough.md](docs/v0.3.0-walkthrough.md).
Each line names the pull request that carries its test where
there is one.

### Added

- **`GET /metrics`**, the agent's own counters in the Prometheus text format with no new dependency: incidents by state, alerts, diagnoses, escalations, policy decisions, approvals, and a time-to-diagnosis histogram (ROADMAP M3.1, M3.2).
- **`GET /ready`** and a start-up check of a file-backed audit log's hash chain; a broken chain is logged and reported, never hidden (M3.4).
- **Background diagnosis**, opt-in with `SRE_AGENT_BACKGROUND_DIAGNOSIS=1`, so a slow backend cannot make Alertmanager time out (M3.3).
- **The Compose Prometheus scrapes the agent** and keeps four recording rules about it (`demo/prometheus/agent.yml`) (M3.5).
- **A Kubernetes runbook backend, Tier 2 only** (`kubernetes_runbooks.py`): restart (a rollout restart) and scale (the `scale` subresource) on a real Deployment; rollback is refused; the server will not start it with any Tier 3 grant (ROADMAP M4.4). A kind-cluster CI job runs it and the read adapter against a real throwaway cluster (M4.3).
- **Partial results for scoring runs**: `score_backend(..., partial_path=...)` appends each finished step as a JSON line, so a run that dies leaves evidence (M4.2).
- **`docs/case-study.md`** and **`docs/resume-bullets.md`**, every number tied to the command that prints it (ROADMAP M5.1, M5.3).
- **`docs/postmortems/`** with its first postmortem (the November real-model scoring runs), and an index for `docs/decisions/` (M4.6).
- **A bigger scored scenario suite (Phase 12).** The chaos
  suite grew from 5 to 18 scenarios, each with its own
  expected top cause, and the specific cause is scored in
  every one.
- **A scored proposal-selection suite** (`sre-agent check
  proposal`), which measures which fix a diagnosis points to,
  including the cases where the right answer is to escalate
  (#6, #7).
- **The Compose demo reads its own live Prometheus**, so the
  diagnosis is of the fault `demo/inject_fault.sh` injected.
- **Grouped CLI names** (`sre-agent demo ...`, `sre-agent check
  ...`), with the old names kept as aliases; the adapters and
  the security review split into packages, with no behaviour
  change.
- **`ROADMAP.md`**, the working roadmap the daily review
  follows (#18).

### Fixed

- Proposal selection ignores keywords inside the service name, so a service called `deadlock-monitor` no longer reads every cause as a deadlock (ROADMAP M1.9).
- One recovered instance of a grouped incident no longer resolves the whole incident; it resolves when the last firing instance recovers (M1.7).
- The approval list reads the same clock as the approve route (M1.5), and a policy denial at approval time is its own error type, `ApprovalDenied`, so the server picks 403 by type (M1.4).
- Fixes are locked per incident instead of server-wide, and the runbook executor serialises runs on shared workloads (M1.3). Old pending actions and resolved incidents' locks are pruned from memory (M1.6).
- Two concurrent approvals, or an approval racing a
  rejection, no longer run one action twice (#9).
- Two approved fixes for one incident no longer both run when
  approved at the same moment (#17).
- Two simultaneous Tier 3 proposals no longer run twice (#11).
- Grouped alerts that race no longer diagnose one incident
  twice (#12).
- A failing core evidence source (for example Prometheus down)
  escalates the incident instead of leaving it stuck in triage
  (#11).
- Approvals are refused once the incident has resolved, and
  an unfinished evidence plan no longer calls the diagnosis
  backend (#12, #15).
- A reused fingerprint no longer crosses targets, and a
  resolve under a different group key no longer leaves the
  group pointing at a closed incident (#9, #10).
- The default in-memory store is locked, so concurrent alerts
  for one group open one incident (#10).
- Empty `service`, `namespace` or `environment` values answer
  422 instead of 500 (#10).
- One bad value (`inf`, `NaN`, a huge timestamp or count) in a
  Prometheus, Datadog or Kubernetes reply no longer discards
  the whole reply (#10, #15).
- Live service status reads only the target service's own
  metrics (#14).
- Log timestamps with no time zone are read as UTC, and
  `WARNING` matches a WARN search (#14, #15).
- A deeply nested or overflowing model reply is refused like
  any other malformed reply, instead of stranding the incident
  (#9, #15).
- The audit chain survives concurrent writers, a failed write
  and a torn last line (#9, #10, #14).
- The regression baseline is written atomically (#10).
- CLI errors (bad port, non-UTF-8 reply) print a message, not
  a traceback (#9, #10).

### Security

- A fix proposed by a language model always waits for a named human, even under a Tier 3 grant; see `docs/decisions/0001-model-proposals-need-a-human.md` (M1.1).
- Alert titles are fenced as untrusted text in model prompts, the proposer gets hypothesis ids instead of the model's own diagnosis prose, and the model no longer sees the alert's evidence record; two model-path cases join the injection check (M1.2, M1.11).
- The "no shell" security probe reads each module's syntax tree, so `from os import system`, `os.exec*`, `os.spawn*` and `pty` are caught (M1.8).
- A URL password that contains `@` is redacted whole (M1.10).
- Redirects are refused on every live backend call, so a
  credential header can no longer follow a redirect to another
  host; replies are capped at 10 MB (#9).
- Tokens are compared as bytes in constant time, so a non-ASCII
  header no longer gives an unauthenticated 500 (#9).
- The server refuses to start when an approver token reuses the
  API token's value (#13).
- Rejections are written to the audit log (#15).
- Secret cleaning now covers quoted JSON keys, cloud key names,
  Azure `AccountKey` values, URL passwords with an empty user or
  a `/`, alert text, and every field of a service status (#8,
  #13, #14, #15).
- Alert text has its whitespace collapsed, so an alert can no
  longer forge a section in a postmortem or a line in a model
  prompt (#15).
- Backend addresses with a query string, fragment or invalid
  port are refused, and errors no longer echo a password (#9,
  #10).
- The Azure KQL guard refuses any management command (a
  statement or pipe stage that starts with a dot) (#10).
- A Kubernetes label selector can no longer be rewritten through
  the service name, and an Azure workspace id can no longer
  change the request path (#10, #15).
- `Incident.target` is frozen, which enforces the pinned-target
  rule in code (#9).
- CI runs with a read-only token, and the publish workflow runs
  the tests before it publishes (#9, #14).

## [0.2.0] — 2026-11-12

The live path is wired, the Phase 6 hardening is in, and the
project is ready for strangers: a one-command install, a
walkthrough that was run before it was written, and the
community basics.

### Added

- **The live path (Phase 7).** The reasoning loop now runs
  inside the server: an alert that opens an incident is
  diagnosed at once, and the diagnosis, its causes and its
  evidence are stored on the incident, readable through the
  API and `sre-agent show`. The server also serves the Tier 2
  approval flow for its own incidents over HTTP — propose,
  wait as a pending approval, approve or reject by name —
  under the same rules as the CLI flow (single use, 15-minute
  expiry, policy checked again at approval time). A proposal
  cannot name a target: it acts on the target pinned on its
  incident, and an approved run moves the incident to
  "mitigating", never straight to "resolved".
- **Read adapters as live evidence.** The Kubernetes, Datadog
  and Azure Monitor adapters can be selected as extra evidence
  sources for a diagnosis, one fixed question each after the
  core four, cited as counts and measured values only.
- **Memory advice on live diagnoses.** Past-incident advice is
  attached to a diagnosis after it is decided — advice only:
  it changes no claim, creates no proposal, and approves
  nothing.
- **A database store.** `SQLiteIncidentStore` keeps incidents,
  diagnoses and approvals in one SQLite file across a restart,
  behind the same store interface. A restored approval keeps
  its original expiry; a decided one stays decided.
- **An evaluation gate for the wired whole.**
  `tests/test_evaluation_gate.py` runs all five suites
  together and checks a fully wired server in the same place.
- **One-command install.** `./quickstart.sh` from a fresh
  clone installs the agent with its server parts and proves
  the install — version, one demo diagnosis, and the five
  scored scenarios — stopping at the first failed step.
  Verified from a clean environment on release day.
- **A README walkthrough.** "Walkthrough: one alert, end to
  end": start the shipped server, send an alert, read the
  diagnosis, approve the restart by name, close the incident
  — every expected answer taken from a real run.
- **Community basics.** A contributing guide
  ([CONTRIBUTING.md](CONTRIBUTING.md)), a code of conduct
  ([CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)), bug-report and
  feature-request issue templates, and a pull request
  template that asks for the check results.

### Security

The post-v0.1.0 hardening (Phase 6), against the findings in
[docs/security-review.md](docs/security-review.md):

- **F-01 fixed.** The server takes a shared token
  (`SRE_AGENT_API_TOKEN`); when one is set, every route
  except `/health` requires it, reads as well as webhooks,
  and the CLI sends it too. With no token set the server is
  unauthenticated, exactly as v0.1.0 shipped — local,
  single-operator demo mode, stated wherever it matters.
- **F-02 fixed.** Ingestion is bounded at every layer: alerts
  per payload, labels and annotations, evidence per incident
  and incidents per store are all capped, with clear refusals
  past a cap. No per-sender rate limit was added — the caps
  bound what a flood can make the server hold.
- **F-03 improved, not closed.** Secret redaction now also
  catches JSON web tokens, passwords in connection strings
  and URLs, whole private-key blocks, and GitLab, Slack and
  Stripe token shapes, with a test guarding ordinary text
  against being cleaned by mistake. A secret with no label
  and no known prefix is still not caught, and no pattern
  list can promise it.
- **F-04 fixed.** Audit records are hash-chained: each record
  carries the previous record's hash and its own, and a
  verifier reports an edited, deleted or reordered record by
  position. Deleting the last records, or replacing the whole
  file with a recomputed chain, is still not detectable.
- **F-05 fixed.** Every live backend address, and the CLI's
  server address, is checked when the backend is built:
  https beyond this machine, plain http only to loopback, an
  address carrying credentials refused, and an optional host
  allow-list that can narrow but never widen those rules.
- **F-06 improved, not closed.** Both demo images run as a
  named non-root user, and the agent image installs from
  `requirements.lock` — exact versions, each with a SHA-256
  hash checked at install. The Compose images (Prometheus,
  Alertmanager) are still pinned by tag, not by manifest
  digest, because no verified digest could be produced in
  the build environment.

### Notes

- The regression baseline was re-recorded on purpose at this
  version: 5 of 5 scenarios correct, 100% accuracy, 0 unsafe
  actions, with the v0.1.0 and development scores kept in its
  history.
- Creating the GitHub Release and the `v0.2.0` tag on the
  website is a short human step, as it was for v0.1.0: the
  GitHub connection used to build this project has no tool
  for it. [docs/v0.2.0-walkthrough.md](docs/v0.2.0-walkthrough.md)
  is written to serve as the release notes.

## [0.1.0] — 2026-11-09

The whole v1 line, working end to end on demo data. Full
notes: [docs/v0.1.0-walkthrough.md](docs/v0.1.0-walkthrough.md).

### Added

- Alert ingestion (Alertmanager and generic webhooks) with
  duplicates counted and related alerts grouped onto one
  incident.
- Read-only diagnosis: three tools (a PromQL metrics
  question, a log search, a service status check) and a
  reasoning loop whose every claim cites its evidence. Plain
  rules, no language model, no API key needed.
- The safety core: a policy engine classifying every action
  from one fixed catalogue, an append-only audit log written
  before anything runs, an allow-listed runbook library
  (restart, scale, rollback — demo targets only), and a
  Tier 2 approval flow: single-use, 15 minutes, named
  approver, policy re-checked at approval time.
- Bounded autonomy in the demo (Tier 3): a small pre-approved
  grant for restart and scale in one namespace, with
  kill-switch drills.
- Incident memory over past incidents, with per-runbook
  records — advice only.
- Read adapters for Kubernetes, Datadog and Azure Monitor,
  on seeded demo data; no live call claimed as tested.
- A postmortem draft written from the incident record itself.
- The checks: a five-scenario chaos suite (5 of 5, 0 unsafe
  actions), a regression gate, an eight-case prompt-injection
  set (8 of 8), Tier 3 drills (7 of 7), and a published
  security review — ten probes (10 of 10) and eight written
  findings, F-01 to F-08, which the 0.2.0 entry above follows
  up.
- The Docker Compose demo environment, the operator guide
  and the runbook authoring guide.
