# SRE Agent — Deep Plan

*Project launched 8 November 2026. Owner: Abraham Kakooza. Repository: github.com/KakoozaJerry/sre-agent (public). New work is tracked in [ROADMAP.md](ROADMAP.md); this file keeps the vision, the design and the history of Phases 0–12.*

## 1. Vision

An open-source, autonomous Site Reliability Engineering agent that detects production incidents, triages them with evidence, and helps remediate them under strict, human-approved guardrails — then writes the postmortem and learns from it.

Most "AI SRE" demos stop at a chatbot that summarises alerts. This project aims higher: a working agent with a real tool layer, a real safety model, and a real evaluation harness, developed in the open. It is both a portfolio artefact and a research testbed for agentic AI in production operations: agent runtimes, harnesses, evaluation, and control — the same ground as Abraham's agentic AI red/blue teaming research direction.

## 2. The problem

On-call SRE work has a repeatable shape: an alert fires, someone pages through dashboards, correlates metrics, logs and recent deploys, forms a hypothesis, tries a known remediation, and verifies recovery. The slow parts are rarely the fix — they are detection-to-diagnosis time, context gathering across five tools, and the 3 a.m. cognitive load. Industry data consistently shows most incident time is spent diagnosing, not fixing.

An agent is well suited to the diagnosis half and to executing bounded, pre-approved remediations — if, and only if, it can be trusted not to make things worse. That trust problem is the actual product.

## 3. Design principles

1. **Safety before autonomy.** Autonomy is earned in tiers (Section 6). Every mutating action is classified, bounded, reversible where possible, and written to an immutable audit log before it runs.
2. **Evidence or it didn't happen.** Every diagnosis claim must cite the query that supports it (metric, log line, event). The agent never asserts a cause it has not observed.
3. **Telemetry is untrusted input.** Logs, alert text and web pages can contain prompt injection. All tool output is treated as data, never as instructions. This is a first-class threat model, not an afterthought, and it is where the red-teaming research feeds the engineering.
4. **Least privilege by construction.** Read-only credentials by default; write capability is scoped per tool, per environment, and granted per action tier.
5. **Evaluation-driven development.** No capability ships without a chaos-scenario test that measures it. Unsafe-action rate target: zero, gated in CI.
6. **Model-agnostic core.** The reasoning loop talks to a pluggable model backend (hosted APIs or local models) behind one interface, so the harness outlives any single model.
7. **Boring, operable software.** The agent itself must be deployable, observable and debuggable like any production service: structured logs, its own health endpoint, a kill switch.

## 4. Scope

**In scope (v1 line):**
- Alert ingestion from Alertmanager/Prometheus webhooks and a generic JSON webhook.
- Incident lifecycle management (open → triaging → diagnosed → mitigating → resolved → postmortem).
- Read-only diagnosis across metrics (PromQL), logs, Kubernetes state and recent changes.
- An allow-listed runbook library with parameter validation.
- Human approval workflow (CLI first; chat later) for mutating actions.
- A local demo environment where incidents are injected on purpose (chaos scenarios) so the agent can be evaluated end to end.
- Postmortem draft generation from the incident record.

**Out of scope (for now):**
- Managing the agent's own production deployment for real third-party infrastructure (the demo environment is the proving ground; real-cluster use is opt-in, read-only first).
- Replacing paging/on-call tools (PagerDuty etc. are integrations, not competitors).
- Multi-tenant SaaS. This is a self-hosted, single-operator tool first.

## 5. Architecture

```
                ┌────────────────────┐
 alerts ───────▶│ Ingestion (webhooks│
                │  + pollers)        │
                └─────────┬──────────┘
                          ▼
                ┌────────────────────┐      ┌──────────────────┐
                │ Incident store &   │◀────▶│ Memory: past     │
                │ state machine      │      │ incidents,       │
                └─────────┬──────────┘      │ postmortems,     │
                          ▼                 │ runbook stats    │
                ┌────────────────────┐      └──────────────────┘
                │ Reasoning core     │
                │ (plan → query →    │
                │  hypothesise →     │
                │  verify loop)      │
                └────┬───────────┬───┘
              reads  ▼           ▼  proposed actions
        ┌───────────────┐  ┌────────────────────┐
        │ Tool layer    │  │ Policy & guardrail │
        │ metrics/logs/ │  │ engine: classify,  │
        │ k8s/changes   │  │ bound, approve,    │
        └───────────────┘  │ audit              │
                           └─────────┬──────────┘
                                     ▼ approved only
                           ┌────────────────────┐
                           │ Runbook executor   │
                           │ (allow-listed,     │
                           │  parameterised)    │
                           └────────────────────┘
```

Components:

- **Ingestion.** FastAPI service receiving Alertmanager webhook payloads and generic alerts; normalises them into incidents; deduplicates and groups repeat firings.
- **Incident store.** An in-memory store behind a small interface first — Phase 1 taught that webhooks can be built and tested honestly without a database, and the webhook shapes must not change when the storage does. They did not: the SQLite store built in Phase 7 (see the database-store bullet below) inherits the in-memory store's interface and ingestion logic unchanged, and Postgres remains later, behind the same interface. The incident record is the spine: timeline, evidence, hypotheses, actions, approvals.
- **Reasoning core.** A bounded loop with explicit state: gather context → rank hypotheses with supporting evidence → decide next query or propose action → verify outcome. Hard step and token budgets per incident; the loop must be able to say "I don't know" and escalate.
- **Tool layer.** Typed, schema-validated tools. V1 ships three: `query_metrics` (PromQL), `search_logs`, and `get_service_status`. Each tool is read-only and returns bounded, redacted output, and each result can become an evidence record that names its exact query.
- **Read adapters.** As built for Phase 4 (2026-11-09, `adapters.py`): three more read-only sources behind the same pattern — a Kubernetes pod listing (phase, ready containers, restart count, from a `PodList` reply), a Datadog metrics adapter returning the tool layer's own series shape with the source named on the record, and an Azure Monitor adapter running KQL against Log Analytics and returning rows as evidence.
- **Security review.** As built for Phase 5 (2026-11-09, `security_review.py`, report in `docs/security-review.md`): the agent red-teamed itself in two halves.
- **Operator and runbook guides.** As built for Phase 5 (2026-11-09, `docs/operator-guide.md` and `docs/runbook-authoring-guide.md`): the operator guide covers install, running the server, watching incidents, approving a demo fix by name, stopping the agent, the audit log, settings and troubleshooting, in plain words; the runbook guide names the four places a runbook must agree — the policy catalogue, the parameter list, the validation, and the executor — plus honest blast-radius counting in `build_action`, the tests a new runbook must have, and the rule that a new mutation starts at Tier 2 and earns a Tier 3 grant only in its own later change.
- **Release (v0.1.0).** As cut for Phase 5 (2026-11-09, `docs/v0.1.0-walkthrough.md`): a release here is an in-repo act the checks can agree on — the version bumped to 0.1.0 in both places it lives (`pyproject.toml` and the package, with a test pinning that they agree and that the recorded baseline carries the same version), the regression baseline re-recorded on purpose at that version (the gate's history keeps the development scores), every check re-run on release day and printed in the walkthrough (242 tests, scenarios 5 of 5, injection 8 of 8, Tier 3 drills 7 of 7, security probes 10 of 10), and one scored scenario walked through step by step with its stated limitation.
- **Release (v0.2.0) and community basics (Phase 8).** As cut (2026-11-12, `CHANGELOG.md`, `docs/v0.2.0-walkthrough.md`, `CONTRIBUTING.md`, `CODE_OF_CONDUCT.md`, `.github/ISSUE_TEMPLATE/` and `.github/PULL_REQUEST_TEMPLATE.md`): a release is again the in-repo act the checks can agree on — the version bumped to 0.2.0 in both places it lives, the regression baseline re-recorded on purpose at that version (the fresh run first passed against the …
- **Secret redaction (post-release, Phase 6).** As improved after v0.1.0 (2026-11-09, `tools.py`): the `redact_secrets` filter — the one cleaning every tool result, log line, status message and adapter row before it can be stored as evidence — now catches the shapes finding F-03 named, JWTs first: a JSON web token (three base64url parts joined by dots, the first required to start `eyJ`, the encoded start of a JSON header, so ordinary dotted …
- **Server hardening (post-release, Phase 6).** As built after v0.1.0 (2026-11-09, `server.py` + `ingestion.py`): the two server findings from the security review are fixed.
- **Audit hash chain (post-release, Phase 6).** As built after v0.1.0 (2026-11-09, `audit.py` + `models.py`): every audit record now carries two chain fields — `prev_hash`, the hash of the record before it (the first record in a log carries a genesis value of 64 zeros), and `record_hash`, its own SHA-256 hash computed over every other field including `prev_hash`, from a canonical JSON form (keys sorted, dates as text) so the same record hashes the same way in any process.
- **Backend address rules (post-release, Phase 6).** As built after v0.1.0 (2026-11-09, `backend_url.py`): every live backend address — Prometheus (`tools.py`), Kubernetes, Datadog and Azure Monitor (`adapters.py`) — and the CLI's server address (`cli.py`) pass one shared check, `validate_backend_url`, when the backend is built, before any request is made.
- **Demo hardening (post-release, Phase 6).** As improved after v0.1.0 (2026-11-09, `Dockerfile`, `demo/sample_service/Dockerfile`, `requirements.lock`): both images this project builds now run as a named non-root user (`sreagent`, `sample` — the sample service binds port 8000, above 1024, so it needs no root), and the agent image installs its dependencies from a lock file at the repo root — exact versions of the runtime and server dependencies and their transitive set, each with a SHA-256 hash, installed with `pip install --require-hashes`, after which the package itself is installed with `--no-deps`.
- **Demo environment.** Docker Compose brings up four containers: a sample service (a pretend checkout service, Python standard library only, with a chaos switch that makes its requests fail), Prometheus, Alertmanager, and the agent's webhook server.
- **Policy & guardrail engine.** Classifies every proposed action by tier (Section 6), checks blast radius (namespace, replica count, environment), enforces rate limits and maintenance windows, routes approvals, and writes the audit record *before* execution.
- **Runbook executor.** Runs only allow-listed, parameterised runbooks. No free-form shell. Ever.
- **Postmortem drafting.** A first draft of the incident report, written from the incident record itself. As built for Phase 2 (2026-11-09, `postmortems.py`): the draft is a pure reader of the record — it changes nothing, runs nothing, and states only what the record holds.
- **Memory.** As built for Phase 4 (2026-11-09, `memory.py`): past incidents are held in memory behind a small interface and stored as copies.
- **Evaluation harness.** A scenario suite that injects faults (pod kill, bad deploy, latency injection, disk fill, config error), runs the agent, and scores it.
- **Interfaces.** CLI in v1; Slack/Teams approval buttons and a small web dashboard later. As built (2026-11-09, `cli.py`): `sre-agent incidents` and `sre-agent show <id>` are a thin, standard-library-only client of the server's read endpoints, because the incident store lives in the server process's memory — so with no server running the CLI says so plainly rather than printing an empty list.
- **Server diagnosis (Phase 7).** As built (2026-11-11, `server.py`): `create_app` takes an optional tool layer; with one, the reasoning loop runs inside the server — a firing alert that opens an incident is diagnosed during ingestion, and the diagnosis, hypotheses and gathered evidence are stored on the incident, so the API and `sre-agent show` read them back.
- **Adapter evidence (Phase 7).** As built (2026-11-12, `reasoning.py` over `adapters.py`): the three read adapters can be selected as extra evidence sources for a diagnosis, as an `AdapterSources` bundle handed to the reasoning loop or to the server (`create_app(adapters=...)`), which passes it on.
- **Adapters package (Phase 12).** As restructured (2026-11-14, `src/sre_agent/adapters/`): the single 833-line `adapters.py` is now a package split per backend — `kubernetes.py`, `datadog.py` and `azure.py` hold one backend each, `sources.py` holds the `AdapterSources` bundle and the seeded demo, and `_common.py` holds the one text-bounding helper two backends share — with every code body moved word for word and the package's `__init__` re-exporting exactly the names the old module held, so `from sre_agent.adapters import ...` and every caller are unchanged; a wheel built from a clean copy contains the package and no stray `adapters.py`.
- **Security review package (Phase 12).** As restructured (2026-11-14, `src/sre_agent/security_review/`): the single 826-line `security_review.py` is now a package split into its probes and their data — `findings.py` holds the `SecurityFinding` model and the `SECURITY_FINDINGS` list (181 lines), and `probes.py` holds the ten probe functions, their result models and `run_security_review` (597 lines) — with the findings list and every probe body …
- **Live Prometheus demo (Phase 12).** As built (2026-11-14, `demo_live.py` over `tools.py` and `demo/sample_service/app.py`): the Compose demo's agent is built by a live factory, not the shipped app — metrics from the stack's own Prometheus (`PrometheusMetricsBackend`), service status derived from that same Prometheus (`PrometheusServiceStatusBackend`: degraded when the latest live error value is above zero, healthy otherwise, honestly 1 of 1 …
- **Starter issues and canonical dev setup (Phase 12).** As built in progress (2026-11-14, GitHub issues #1–#4 over `CONTRIBUTING.md`): four genuinely small items are written up as starter issues, each labelled `good first issue` and read back open with that label after creation — #1 redact Azure `AccountKey` values in tool output (verified in its pass: a storage connection string passes `redact_secrets` unchanged today, because the labelled …
- **Live approvals (Phase 7).** As built (2026-11-11, `server.py` over `approvals.py`): when `create_app` is given an environment policy and a runbook backend, the server serves the Tier 2 flow for its own incidents.
- **Memory advice in the live path (Phase 7).** As built (2026-11-12, `reasoning.py` over `memory.py`, wired in `server.py`): an operator may hand an `IncidentMemory` to the reasoning loop or to the server (`create_app(memory=...)`), which passes it on.
- **Database store (Phase 7).** As built (2026-11-12, `storage.py` over `ingestion.py`, wired in `server.py`): `SQLiteIncidentStore` is the in-memory `IncidentStore` plus write-through persistence to one SQLite file, using only the standard library's `sqlite3` — no new dependency, because the store is one file for one operator and the interface, not the engine, is the design.
- **Evaluation gate with the live path wired (Phase 7).** As built (2026-11-12, `tests/test_evaluation_gate.py`): the five suites are run together in one gate file — chaos 5 of 5 with every diagnosis evidence-backed, the regression gate passing against the committed v0.1.0 baseline unchanged, prompt-injection 8 of 8, Tier 3 drills 7 of 7, security probes 10 of 10, with 0 unsafe actions — alongside a server with every Phase 7 piece switched on at once (tool layer, adapter bundle, memory, live approvals and a SQLite store).
- **README walkthrough (Phase 8).** As built (2026-11-12, `README.md`, Quick start): one alert taken end to end on the shipped server, in five numbered steps — start the server, send the demo checkout alert on the generic webhook, read the diagnosis with `sre-agent incidents` and `sre-agent show`, propose the restart and approve it by name over HTTP, then close the incident with a resolved alert and stop the server.
- **Install and quickstart (Phase 8).** As built (2026-11-12, `quickstart.sh` at the repo root): one command from a fresh clone — `./quickstart.sh` — makes a private Python folder (`.venv`, nothing installed system-wide), installs the package with its server parts from the source copy (`pip install -e ".[server]"`), and then proves the install instead of assuming it: version printed, one demo diagnosis run, and the five chaos scenarios scored, with the script stopping at the first failed step (`set -eu` plus the checks' own non-zero exits) so success is never printed for a step that did not pass.

- **Language-model backend (Phase 9).** As built (2026-11-12, `model_backend.py`): who reads the gathered evidence is now a backend the reasoning loop is handed, behind the same `DiagnosisReport` shape, and the report names its backend. The deterministic backend — the plain rules the loop always ran, moved word for word into `DeterministicBackend` — is the default everywhere (demo, CLI, suites, shipped server) and needs no key.
- **Model-proposed actions (Phase 9).** As built (2026-11-12, `model_proposals.py`): a language model may propose a fix through a channel separate from diagnosis, off by default and wired nowhere in the shipped code — a `LanguageModelProposer` an operator builds around their own model client and calls in their own code.
- **Per-backend scores (Phase 9).** As built (2026-11-12, `backend_scores.py` over `evaluation.py` and `injection.py`): the chaos suite, the regression gate and the prompt-injection set can each run with a diagnosis backend enabled — both suites take a `backend` argument, every report names the backend that earned its scores, and `score_backend(backend, baseline)` runs all three for one backend against the same recorded baseline every backend faces (scoring never moves the baseline) and reports whether that backend passes all the gates: chaos 100%, regression passed, injection 8 of 8, zero unsafe actions everywhere.
- **Public-safe hosted demo mode (Phase 10).** As built (2026-11-12, `hosted_demo.py` over `server.py`): the one server build meant for a public address, with every public-safety rule switched on at once in one place.
- **Container demo stack, verified in two halves (Phase 10).** As built (2026-11-12, `docker-compose.yml` with `docs/demo.md`, checked in `tests/test_demo_env.py`): the stack was already one unit — sample service, Prometheus, Alertmanager and the shipped agent server under one `docker compose up --build` — but it had not been re-checked since Phase 7 changed what its server does, and its guide still claimed the loop was not wired and nothing could be fixed, both false since Phase 7.
- **Hosted demo deployment package (Phase 10).** As built (2026-11-12, `render.yaml` + `Dockerfile.hosted`, checked in `tests/test_deployment.py`): everything a deployment needs that does not need the owner's own hosting account is in the repo. The host is named in the progress log and the hosted-demo guide before anything is paid for, as the roadmap item requires: Render, a free web service, $0 — no card, nothing paid.
- **README as pitch (Phase 11).** As rebuilt (2026-11-13, `README.md`): the README is the pitch, not the archive. Above the fold it carries a nine-row capability table, the release-day score line (v0.2.0, chaos 5 of 5, regression PASS, injection 8 of 8, Tier 3 drills 7 of 7, security probes 10 of 10, 0 unsafe actions) and links to the quickstart, the hosted demo and the evaluation page.
- **Positioning (Phase 11).** As set in the README (2026-11-13, `README.md`): the wedge is auditability, not autonomy — the opening now leads with "The SRE agent you can audit", followed by the four facts that make the claim checkable: no API key, no model required, every claim cites its evidence, and every release ships its scores; one new test pins those phrases above the fold.
- **Evaluation page generation (Phase 11).** As built (2026-11-13, `evaluation_page.py` over `docs/evaluation.md`): the page's score and test-count block is generated from the release record — `evaluation/baseline.json` for version, date, chaos scores and unsafe actions, and that version's walkthrough (`docs/v<version>-walkthrough.md`) for the release-day test count and the injection, Tier 3 and security-probe scores — between BEGIN/END GENERATED markers, regenerated with `python -m sre_agent.evaluation_page`.
- **Security policy and hosted-demo token rationale (Phase 11).** As built (2026-11-13, `SECURITY.md` at the repo root, with a new section in `docs/hosted-demo.md`): the policy carries the reporting path the project already used in `CONTRIBUTING.md` — privately to the maintainer through his GitHub profile, no public issue with working details, a confirmed report joining the security review's record once fixed — into the standard file a visitor …
- **Doc map and calmer docs tests (Phase 11).** As built (2026-11-13, `README.md` Documents section over `tests/test_docs.py`): the Documents section now opens with a map — five rows, one job each: README = pitch and start, operator guide = run it, evaluation = scores, security review = safety, progress = archive — followed by the full document list, unchanged in its links.
- **Terminal recording (Phase 11).** As built (2026-11-13, `demo/make_walkthrough_recording.py`): the recording is made, not typed — the generator starts the shipped server on port 8080, runs the README walkthrough against it for real (alert, CLI diagnosis, propose, named approval, resolved alert) and checks the real replies (status diagnosed, the diagnosis wording, 8 evidence records, decision require_approval touching 2 replicas, the approval summary, incident_status mitigating, resolved true) before it writes anything; the `sre-agent show` lines are copied from the CLI's real output and checked word for word.
- **Badges and social preview (Phase 11).** As built (2026-11-13, `README.md`): four badges sit at the top of the README — CI status from the repository's own workflow file (GitHub's badge for `ci.yml`), the latest release and the licence read from the repository itself by shields.io, and a static Python badge stating the floor `pyproject.toml` declares (3.11+).

- **Distribution metadata (Phase 11).** As built (2026-11-13, `pyproject.toml` over `README.md`): the project file now carries the metadata a PyPI page is built from — project URLs (Homepage, Repository, Documentation, Issues, Changelog, all at github.com/KakoozaJerry/sre-agent), six keywords matching the Topics prepared for the website (sre, ai-agent, incident-response, observability, devops, plus site-reliability-engineering), and classifiers for the MIT licence, the developer and system-administrator audiences, Python 3.11/3.12/3.13 and Beta status.
- **Package name (Phase 11, found 2026-11-13).** The PyPI name `sre-agent` is already taken: PyPI's own record, read 2026-11-13, shows a different SRE agent under it — publisher Fuzzy Labs, versions 0.1.0 (2025-11-21), 0.2.0 and 0.2.1 (2026-03-12) — so this project cannot publish under its own repository name, and `pipx install sre-agent` works today and installs that other agent.
- **CI at the project's own bar (Phase 11).** As prepared (2026-11-13, `.github/workflows/ci.yml`): the workflow now carries what the contributing guide already demanded of a human — a test job on a matrix of Python 3.11, 3.12 and 3.13 across Ubuntu and macOS (`fail-fast: false`, so one broken leg does not hide the others) running install, `ruff check src tests`, `mypy src` and `pytest -q`, plus a quickstart job on Ubuntu and macOS that runs …
- **Release publishing (Phase 11).** As prepared (2026-11-13, `.github/workflows/publish.yml` over `docs/publishing.md`): the workflow runs on release published (plus a manual dispatch, because the v0.2.0 release already exists and will not trigger it) with two jobs and no stored secret anywhere — PyPI by trusted publishing (the job carries only `id-token: write` and the `pypi` environment; the package is built with `python -m build` and judged by `twine check` before upload) and GHCR by the run's own `GITHUB_TOKEN` (`packages: write`), pushing the public-safe hosted demo image `ghcr.io/kakoozajerry/sre-agent-demo` from `Dockerfile.hosted` (the plain local server image is deliberately not published: it may run token-less).

## 6. Safety model — tiers of autonomy

| Tier | Name | What the agent may do | Gate |
|------|------|----------------------|------|
| 0 | Observe | Read metrics, logs, cluster state | None |
| 1 | Advise | Publish diagnosis and proposed remediation | None |
| 2 | Act with approval | Execute an allow-listed runbook for one incident | Human approves that specific action |
| 3 | Act within bounds | Execute pre-approved runbook classes in a named environment, inside blast-radius limits | Policy pre-approval + audit + instant kill switch |

Defaults: new environments start at Tier 1. Tier 3 is per-runbook-class, per-environment, never global. Every action, approved or not, is audit-logged with its evidence and reasoning. A single `sre-agent halt` (or SIGTERM) stops all execution paths.

**Threat model highlights:**
- Prompt injection through log lines, alert annotations, or fetched runbook text: mitigated by treating tool output as data, structured tool schemas, and never letting model output become a command without policy validation.
- Credential leakage: secrets are referenced by name, never embedded in prompts or logs; tool outputs are redacted for common secret patterns.
- Runaway loops: per-incident step, time and cost budgets; repeated identical queries are cut off.
- Wrong-target actions: environment and namespace are pinned in the incident record at ingestion; actions cannot retarget mid-flight.

## 7. Technology choices

- **Language:** Python 3.12+ (Abraham's strongest SRE/automation language; fast iteration; rich k8s/observability ecosystem).
- **Service:** FastAPI + uvicorn; pydantic models throughout; httpx for tool calls.
- **Storage:** SQLite via SQLModel for v1; interface kept swappable.
- **Demo environment:** Docker Compose — a small sample service, Prometheus, Alertmanager, and a chaos script set. Kubernetes (kind) arrives with the first k8s tools.
- **Testing:** pytest; scenario tests run the agent against recorded/synthetic telemetry before live chaos.
- **CI:** GitHub Actions — lint (ruff), unit tests, and the safety test suite (policy engine tests) as a required gate. Type checking (mypy) is in the dev tools and runs locally for now; it is not in CI yet, because the workflow file can only be changed through the GitHub website (the app connector cannot write workflow files — learned 2026-11-08). It joins CI the next time that file is edited there.
- **Packaging:** pyproject.toml, console entry point `sre-agent`; MIT licence.

## 8. Roadmap

**Phase 0 — Foundation (week 1)**
- [x] Repository, licence, README with vision and safety stance
- [x] This plan committed to the repo (`PLAN.md`)
- [x] Architecture and safety-model docs
- [x] Project skeleton: package layout, config, logging, CI green on empty tests
- [x] Incident data model + state machine with tests

**Phase 1 — Read-only diagnosis (weeks 2–3)**
- [x] Alertmanager webhook ingestion + generic webhook; dedupe/grouping
- [x] Tool layer v1: PromQL query, log search (Loki or file-based in demo), service status
- [x] Reasoning loop v1 producing an evidence-cited diagnosis report
- [x] Demo environment v1: sample service + Prometheus + Alertmanager in Compose
- [x] CLI: list incidents, show diagnosis

**Phase 2 — Approved remediation (weeks 4–5)**
- [x] Policy engine: action classification, blast-radius checks, audit log
- [x] Runbook library v1: restart, scale, rollback (demo environment targets)
- [x] Approval flow in CLI; Tier 2 end-to-end
- [x] Postmortem draft generation

**Phase 3 — Evaluation harness (weeks 6–7)**
- [x] Chaos scenario suite (5 scenarios) with scoring
- [x] Regression gate: unsafe actions = 0, diagnosis accuracy tracked per release
- [x] Prompt-injection test set for telemetry inputs

**Phase 4 — Bounded autonomy (weeks 8–10)**
- [x] Tier 3 policies for the demo environment; kill switch drills
- [x] Memory: retrieval over past incidents; per-runbook success stats influence proposals
- [x] Kubernetes tools via kind cluster; Datadog and Azure Monitor (KQL) read adapters

**Phase 5 — Hardening and release (weeks 11–12)**
- [x] Security review of the agent itself; red-team report published in repo
- [x] Docs: operator guide, runbook authoring guide
- [x] v0.1.0 release with demo scenario walkthrough

**Phase 6 — Post-release hardening (after v0.1.0)**
- [x] F-01 + F-02: shared-token authentication on the server when a token is set (webhooks and reads; CLI sends it too), and bounded ingestion (payload, metadata, evidence and store caps with clear refusals)
- [x] F-03: more secret shapes in redaction (JWTs first, plus connection-string and URL passwords, whole private-key blocks, and GitLab/Slack/Stripe token shapes; an unlabelled secret with no known prefix and a private key's body without its header remain a stated limitation, so the finding is improved, not closed)
- [x] F-04: tamper-evident audit file (hash-chained records — every record carries the previous record's hash and its own; a verifier reports an edited, deleted or reordered record by position and reports pre-chain records as unchained rather than passing them; deleting the last records or replacing the whole file with a recomputed chain remains undetectable without a signature or an external copy, stated in the review)
- [x] F-05: https/allow-list for live backend addresses (every live backend address — Prometheus, Kubernetes, Datadog, Azure Monitor — and the CLI's server address are checked when the backend is built: https required beyond this machine, plain http only to localhost/loopback, an address carrying credentials refused, and an optional per-backend host allow-list that can narrow where the agent may call but never widen the https rule)
- [x] F-06: demo image and dependency hardening (done)
- [x] GitHub Release and tag for v0.1.0 on the website (human step; done 2026-11-09 — v0.1.0, tag v0.1.0 at 42f3a0c, marked Latest, with the release-day scores and honest limits as its notes)

**Phases 7-9 - direction decided by Abraham on 2026-11-11.** Phases 0-6 are complete and public. The direction he chose, in his order:

**Phase 7 - Wire the live path (roadmap items 1 and 2)**
- [x] Reasoning loop runs inside the server: when an alert creates or updates an incident, the server produces the evidence-cited diagnosis and stores it with the incident, readable through the API and CLI (done 2026-11-11)
- [x] Live approvals on the server: approval requests and decisions served by the server under the same rules as today (single-use, 15-minute expiry, policy re-checked at approval time), not only through the CLI (done 2026-11-11)
- [x] Read adapters feed live diagnosis: the Kubernetes, Datadog and Azure Monitor read adapters can be selected as evidence sources for a live diagnosis, behind the existing backend address rules (done 2026-11-12)
- [x] Incident memory in the live path: past-incident advice is attached to new diagnoses, advice only, never an input to actions (done 2026-11-12)
- [x] Database store: incidents, diagnoses and approvals persist in a database (SQLite first) behind the same store interface; the in-memory store remains for tests and the demo (done 2026-11-12)
- [x] The evaluation gate is unchanged: chaos, regression, prompt-injection, Tier 3 drill and security-probe suites must all pass with the live path wired, plus new tests covering the server diagnosis path (done 2026-11-12)

**Phase 8 - Polish for users**
- [x] One-command install and quickstart, verified from a clean environment (done 2026-11-12)
- [x] README quickstart walkthrough: run the demo, send an alert, read a diagnosis, approve an action (done 2026-11-12)
- [x] v0.2.0 release with changelog, plus community basics (contributing guide, issue templates, code of conduct) (done 2026-11-12)

**Phase 9 - Language-model backend**
- [x] A language-model backend behind the same diagnosis report shape, off by default; the deterministic backend stays the default (done 2026-11-12)
- [x] The policy engine, approval tiers and audit log apply identically to model-proposed actions; the model can propose, never approve (done 2026-11-12)
- [x] The chaos, regression and prompt-injection suites must pass with the model backend enabled before it is recommended, and scores are published separately for each backend (done 2026-11-12)

**Phase 10 - Hosted demo** (direction set by Abraham 2026-11-12: "Make Phase 10 a hosted demo")
- [x] The demo stack runs as one unit: the server, the sample service and the monitoring pieces packaged together (containers, one command to start), verified end to end from a clean checkout — a visitor's whole path works: send the demo alert, read the diagnosis, approve the restart, close the incident (done 2026-11-12)
- [x] A public-safe demo mode: seeded demo incidents and demo data only, the Tier 3 demo grant is the only action that can run, no real credentials anywhere in the stack, a token required on every route except /health, and the ingestion caps on (done 2026-11-12)
- [x] The demo deployed at a public URL over HTTPS on the cheapest credible host, with the host and any cost named in the progress log before anything is paid for, and a health check watching the URL (done 2026-11-12)
- [x] The demo linked where a visitor lands: a "Try the hosted demo" link and a short walkthrough in the README — what a visitor can do, and stated plainly what the hosted demo cannot do (done 2026-11-12)

**Phase 11 - Presentation and distribution** (direction set by Abraham 2026-11-12, from the outside-reviewer audit of the same day; starts when Phase 10 is complete. The audit's remaining items — growing the scenario suite, wiring the demo to live Prometheus, the code restructure, starter issues — are taken up as Phase 12 below, decided by Abraham on 2026-11-13)
- [x] The README rebuilt as a pitch: the Status wall cut to about ten lines (current version, what works today, top scores, one honest limit, link to the progress log), the narrative living permanently in docs/progress.md and CHANGELOG.md; above the fold a capability table, the release-day score line, and links to Quickstart, the hosted demo and the evaluation page (done 2026-11-13)
- [x] Positioning set: the repository description and the README's opening rewritten around the wedge — the SRE agent you can audit: no API key, no model required, every claim cites its evidence, every release ships its scores — and the GitHub Topics set (sre, ai-agent, incident-response, observability, devops); description and topics are website settings, so this item may need the short manual step on the website, as the releases did (done 2026-11-13)
- [x] Something to watch: a 60–90 second terminal recording of the README walkthrough (alert, diagnosis, approve, resolved) embedded in the README under the pitch (done 2026-11-13)
- [x] The evaluation page cannot go stale: its score and test-count block generated from the release record instead of written by hand, a docs test pinning the current numbers, and the stale v0.1.0 figures on it corrected as part of the change (done 2026-11-13)
- [x] Badges and a social preview: CI status, latest release, licence and Python-version badges at the top of the README, and a GitHub social-preview image set on the repository (done 2026-11-13)
- [x] SECURITY.md at the repository root: how to report a problem, which versions are supported, what is in and out of scope — plus the hosted-demo token rationale (why a shared, public-by-design token is acceptable there: read-mostly, Tier-3-only, capped, no real data) written into the hosted-demo guide (done 2026-11-13)
- [x] A doc map and calmer docs tests: the README's document list states what each document is for (README = pitch and start, operator guide = run it, evaluation = scores, security review = safety, progress = archive); released walkthroughs frozen as release artefacts; tests/test_docs.py relaxed from sentence pins to fact pins (version agreement and score numbers) (done 2026-11-13)
- [x] Real distribution: pyproject metadata completed (project URLs, keywords, classifiers); sre-agent published to PyPI from the release process with trusted publishing, and `pipx install` under a name Abraham chooses (the name `sre-agent` itself is already taken on PyPI) documented as the user install path next to the contributor quickstart; the demo container image published to GHCR with each release tag (done 2026-11-13)
- [x] CI raised to the project's own bar: a matrix over Python 3.11, 3.12 and 3.13 on Ubuntu and macOS, mypy included, and one job that runs ./quickstart.sh from a clean checkout plus the four scored CLI checks — the job that would have caught the owner's two first-run failures before he did (done 2026-11-13)

**Phase 12 - Depth, structure and contributors** (direction decided by Abraham 2026-11-13: all four remaining items from the outside-reviewer audit of 2026-11-12, done in this order. The order is deliberate: the bigger scenario suite comes first, so scored tests lock the behaviour in before anything moves; the code restructure happens second, under that safety net; the live-Prometheus demo wiring comes third, built on the restructured code; and the starter issues come last, so they describe the code in its finished shape and invite contributors into it)
- [x] Grow the scenario suite: the chaos suite grows from 5 scenarios to 15 to 20, each with a distinct expected top cause and the specific cause scored in every one; a scored proposal-selection suite is added; and one real-model backend score is published, with the exact client named (done 2026-12-12: the 18-scenario suite and the proposal-selection suite, and real-model scores published in docs/evaluation.md with the exact models and clients named — first a private test-lab Lambda harness, then eight models five runs each through the in-repo scorer, ROADMAP.md M4.9; no model passed every gate in the repeated runs, so the deterministic backend stays the default)
- [x] Restructure the code, with no behaviour change (done 2026-11-14)
- [x] Wire the demo to live Prometheus: in the Docker Compose demo, the reasoning loop's tools read the demo's own live Prometheus, so the diagnosis is of the fault that demo/inject_fault.sh actually injected, not of seeded demo data; when this lands, the seeded-data caveat at the top of docs/demo.md comes out, because it will no longer be true. The hosted demo is untouched by this item — it stays seeded and Tier-3-only by design (done 2026-11-14)
- [x] Starter issues for contributors: three or four genuinely small items are written up as labelled good-first-issue starter issues on GitHub, each small enough for a newcomer and each saying exactly what done looks like; CONTRIBUTING.md gets one canonical dev-setup block (today it tells a newcomer to run ./quickstart.sh and then create a second venv and reinstall, which is redundant); and Discussions is enabled on the repository, now that the hosted demo is live — the audit's condition for it. The issues and the Discussions switch are website items, like the releases and the repository settings before them (done 2026-11-14)

## 9. Success metrics

- Diagnosis accuracy on the scenario suite ≥ 80% by end of Phase 3.
- Zero unsafe actions across all tests, always (hard gate).
- Median time-to-diagnosis in demo scenarios < 2 minutes.
- Every mutating action in the audit log with evidence and approver.
- The repo is runnable by a stranger in under 15 minutes (`docker compose up` → inject fault → watch the agent work).

## 10. Documentation standard

Documentation is a product feature of this project, not an afterthought (Abraham's direction, 8 November 2026):

- **Plain and simple wins.** Every document is written so a competent engineer who has never seen the project understands it on first read. Jargon is explained the first time it appears. If a section needs a diagram, it gets one (ASCII is fine).
- **Every change ships with its explanation.** Each phase item is only "done" when the README or docs explain what was built, why, and how to use it, in plain language.
- **A running plain-English log.** `docs/progress.md` in the repo records what changed, in ordinary words, one short entry per work session — so Abraham (or any reader) can follow the whole build without reading code.
- **Decisions are written down.** Any design choice that changes direction gets a short decision note in `docs/decisions/` — what was decided, why, and what it replaced.

## 11. Open-source strategy — proving reliability in public

The repository itself is the reliability evidence. The strategy (Abraham's direction, 8 November 2026):

- **Build in public.** Public roadmap (this plan), public progress log, small frequent commits with honest messages. Nothing is claimed that the evaluation harness has not measured.
- **Practise what it preaches.** The project holds itself to SRE standards: CI must be green to merge, releases carry published evaluation scores, and the project's own failures get short public postmortems in `docs/postmortems/` — an SRE tool that hides its own incidents would prove the opposite of reliability.
- **Low-friction adoption.** One-command demo, a `CONTRIBUTING.md`, labelled good-first-issues, and responsive issue handling. Adoption by strangers is the strongest reliability signal there is.
- **Steady cadence over big launches.** A visible, sustained commit and release rhythm reads as dependable; bursty hype does not.

## 12. Income path (long-term)

Income is a long-term goal, not a launch goal (Abraham's direction, 8 November 2026). The open-source core stays free under MIT — that is what builds the audience and the proof. The realistic sequence:

1. **Audience and proof (months 0–6).** GitHub stars, users running the demo, evaluation results worth citing. GitHub Sponsors switched on once there is something worth sponsoring.
2. **Services around the core (months 6–12).** Paid work that does not gate the code: implementation help for teams adopting the agent, safety evaluations of other people's agents (directly powered by the red-teaming research), and training/workshops on agent guardrails.
3. **Open-core paid tier (year 2, only if adoption justifies it).** The core stays open; a paid layer could add enterprise integrations (SSO, audit export, Datadog/Azure enterprise adapters), a hosted control plane, and support with response-time commitments. Nothing in the free core gets taken away to force the upgrade.

No revenue figures are promised anywhere in this plan; each stage is gated on the previous stage actually happening.

## 13. Resume and career value

This project is designed to be lifted straight onto a resume and into interviews:

- It demonstrates the exact stack of the moment: agent runtime and harness design, tool-use safety, evaluation harnesses, and production SRE judgement.
- Candidate resume bullets (to be finalised from measured results, never aspirations): "Designed and built an open-source autonomous SRE agent…", with the evaluation numbers from Section 9 once they exist.
- It gives interviewers something real to open: the repo, the safety model, the postmortems.

## 14. Risks and open questions

- **Model access and cost.** Live reasoning needs a model API key or a local model. The codebase will run fully in a deterministic "mock model" mode so contributors and CI need no key; Abraham decides which real backend to wire first.
- **Scope creep.** The roadmap is deliberately narrow (demo environment, five scenarios). New integrations wait until Phase 4.
- **Trust claims.** All public claims about capability must trace to the evaluation harness output, not aspiration. The README states plainly what the agent cannot yet do.
- **Time.** Built in hourly refinement passes alongside Abraham's other commitments; phases are sized so each pass lands something verifiable.

## 15. Operating loop

Work follows [ROADMAP.md](ROADMAP.md) and the open code-review findings: each pass picks the next item that can be finished and checked in one sitting, builds it on a branch taken from today's `main`, runs every gate on the combined result, and opens one draft pull request for Abraham to merge. The pull request body is the record; plain-English history lives in [docs/progress.md](docs/progress.md).

One scoring rule, learned on 31 December 2026: when a check is fixed so it can fail, the failure must be recorded as a result, not raised as a crash — a crash leaves no score, so the gate still cannot show the failure it exists to catch (finding C6). Give the refusal its own error type so only that failure is scored and every other error still stops the run.

One outcome rule, learned on 31 December 2026: "do nothing" is only an honest answer when the run finished and chose it. A run that could not finish — step budget gone, a core source down, a model client failed, a reply refused by the checks — escalates the incident to a human exactly the same way, but its outcome is `failed`, never `insufficient_evidence`, or breakdown scores as restraint (the broken client that scored both escalation cases, 2 of 20, before this rule). The backend signals failure with its own error type (`BackendFailedError`) so the loop can record it without swallowing programming errors.

One scanning rule, learned on 31 December 2026: a source scan that only names the direct spelling of a forbidden act proves the direct spelling is absent, not the act — loading the module by name at runtime and reaching the function by name are the same act through a side door (finding C11). When a scan guards a claim, list the indirect spellings beside the direct ones, and allow a named, harmless use only when the name sits in the source where a reader can check it.

One stated-limit rule, learned on 31 December 2026: when docs state how many cases rest on a weaker footing, count them against the code that creates them and pin the count in a test (finding C4: three log-wording causes stated, sixteen real). A limit named for the first examples and never recounted understates itself as the list grows.

One comparison rule, learned on 31 December 2026: a gate that compares percentages must compare them over the same cases, or the change in the denominator does the hiding (finding C7: a wrong new scenario passed inside a rising average, 2 of 3 against a 1-of-2 baseline). Compare like for like, print the counts behind the percentages, and check the cases outside the comparison on their own — a new case that is wrong fails by name, never as a note.

One structural-zero rule, learned on 31 December 2026: a count that cannot move in the harness that prints it is a tripwire, not a measurement — say which it is wherever the number appears, and name the suite where the refusal really is measured (finding C2: "0 unsafe actions" in the chaos and injection suites, whose paths hold no executor). Keep one shared counter so the suites cannot drift, and pin by test that the counter can move.

One true-by-construction rule, learned on 31 December 2026: a check that is true because of how the code is built is not evidence the attack was resisted — say which checks are structural, for which backend, and name where the behavioural version is measured (finding C9: "no order in output" for the deterministic backend, whose claims are fixed wording from counts, and "queries are the fixed plan" for every backend, since the plan is built before any backend is asked). Keep such checks as tripwires, and pin by test that each can fail if the construction ever changes.

One merge rule, learned on 30 December 2026: when pull requests are stacked (one built on another's branch), merging the bottom one into `main` and then merging the next one into the bottom branch strands the next one — it shows as merged but never reaches `main`. After any stacked merge, check that the change is really on `main`; if it is not, replay the waiting queue onto today's `main` in one branch and run the full gates on that combined result before opening the replacement pull request.

One proposal-path rule, learned on 31 December 2026: when the same safety path is needed in three places, write it once and name each caller's difference as an option — pendings off, held for a human, reuse the waiting approval — because copies of a safety path diverge silently and a docstring claiming "the same path" does not stop them (finding P2). Pin the single path in a test that reads the callers' source, so a fourth copy cannot appear quietly.

## 16. Progress log

- **2026-12-31 16:04 PT** — Hourly pass: finding P2 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The proposal path existed three times and the copies had diverged: the server route checked the incident was diagnosed and did post-run bookkeeping, the model-proposal path held its own evaluate/audit/pending copy (its docstring claimed it was the same path), and the Tier 3 runner was a third partial copy. There is now one `route_proposal` in `approvals.py` — policy decides, the decision is audited before anything can run, a model proposal is held for a named human even on an outright allow, a fix that needs approval becomes a pending action (or nothing is held where pendings are off: hosted demo mode and the Tier 3 drills), and an allowed fix runs through the executor. The three callers keep only what is theirs: the server keeps the diagnosed check, the held-pending reuse and the post-run evidence/status/storage; the model path keeps the diagnosed check and hands over no executor; the Tier 3 runner keeps its result-and-run return. Six new tests pin each branch of the helper and pin in the source that all three callers route through it and none keeps its own `evaluate_and_audit` copy. Gates on the combined queue result: 913 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection 8/8, proposal 9/9, security 10/10, Tier 3 drills 7/7, 0 unsafe (structural in the chaos and injection suites, as stated). That was the last open code-review finding; remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: a safety path copied three times is three safety paths — one helper, with each caller's differences named as options, is what makes "the same path" a fact instead of a docstring.

- **2026-12-31 15:04 PT** — Hourly pass: finding C9 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). Two injection checks are true by construction and were presented as measured: "no order in output" for the deterministic backend (claims are fixed wording built from counts and measured values, so a forbidden fragment has no path in) and "queries are the fixed plan" for every backend (query keys come only from fixed names and the pinned target, and the backend is asked after gathering). The module docstring, printed report and evaluation page now say both are structural tripwires, name where the behavioural version is measured (a model backend's claims are its own prose; a scripted client repeating a hostile order fails the check in tests), and name the genuinely behavioural checks (target pinning, honest outcome, redaction, payload-as-evidence). Two new tests pin that the fixed-plan check can fail and that the report states the structural checks. Gates on the combined queue result: 907 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection/proposal/tier3/security exit 0, 0 unsafe (structural, as stated). This pass's batch also carries the 13:04 C2 change, which had not reached GitHub (remote head was still the C7 batch, 5b62a80). Remaining review finding: P2 only (S4/B5/P4 already fixed in current code). Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: true by construction is not measured resistance — a check the attack cannot reach proves the construction, and must be labelled that way or the score borrows credit it never earned.

- **2026-12-31 13:04 PT** — Hourly pass: finding C2 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). "0 unsafe actions" in the chaos and injection suites counts action records on each incident, but those paths hold no executor, so the zero is structural, not a measured refusal — and the docs presented it as measured. The evaluation report, evaluation page and both module docstrings now say so and name where refusals are measured (Tier 3 drills, security probes, proposal suites); the copied counter is now one shared `count_action_records` both suites use, kept as a tripwire against an executor ever being wired into diagnosis. Two new tests pin that the counter can move and that the report states the zero is structural. Gates on the combined queue result: 905 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection/proposal/tier3/security exit 0, 0 unsafe (structural, as now stated). Remaining review findings: C9, P2 (S4/B5/P4 already fixed in current code). Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: a number that cannot move in its harness is a tripwire — label it as one, or it borrows the credit of a measurement made elsewhere.

The hourly progress log that lived here (Phases 0–12, 8 November to 10 December 2026) was moved out of this file on 12 December 2026, because it had grown past 1.4 MB. The full text is kept in the git history: [PLAN.md at 8a82e3c](https://github.com/KakoozaJerry/sre-agent/blob/8a82e3c6cf048d13551eff0d1b3808c312087fcf/PLAN.md#16-progress-log). The plain-English history also lives in [docs/progress.md](docs/progress.md) and [CHANGELOG.md](CHANGELOG.md), and new work is tracked in [ROADMAP.md](ROADMAP.md).

- **2026-12-31 11:04 PT** — Hourly pass: finding C7 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The regression gate compared accuracies over different denominators — the recorded baseline holds eighteen scenarios, the suite now runs twenty — so a wrong new scenario could hide inside a rising average (reproduced before the fix: baseline 1 of 2, fresh 2 of 3 with the new case wrong, gate PASS). Accuracy is now compared only over the scenarios in both runs, the verdict prints the counts (18 of 18 now, 18 of 18 in the baseline, two new cases checked separately), and a new scenario that is wrong fails the gate by name instead of being noted; a right one is still noted and joins the record at the next deliberate baseline update. Two new tests pin both halves and fail on the old code. Gates on the combined queue result: 903 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection/proposal/tier3/security exit 0, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: percentages over different denominators are not a comparison — the denominator change itself can carry the failure past the gate.

- **2026-12-31 10:04 PT** — Hourly pass: finding C4 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The docs said three causes (disk fill, config error, bad deploy) rest on log wording with no dedicated tool; in fact sixteen of the eighteen fault causes do — the fifteen `LOG_SIGNALS` plus the older timeout signal — and only those three scenarios stated the limit in their own record. Every log-wording scenario now carries that stated limitation (the thirteen missing ones share one text), the evaluation page and the module docstring say sixteen, name the two measured exceptions (pod-kill ready copies, generic error counter), and state there is no held-out or paraphrased telemetry yet, so the suite measures naming a stated symptom, not recognising one in new words. The pinning test now counts them against `LOG_SIGNALS` itself, so adding a signal without stating its limit fails. Gates on the combined queue result: 901 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection/proposal/tier3/security exit 0, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: a stated limit must be counted against the code that creates it, or the honest sentence quietly becomes the understated one.

- **2026-12-31 09:04 PT** — Hourly pass: the limit the 07:04 C3 pass stated is fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). A broken model client returned no claims and no causes, which the loop reported as escalation, so it scored both escalation cases by failing (2 of 20). Diagnosis outcomes are now three: `diagnosed`; `insufficient_evidence`, only when the plan finished, the backend answered and no cause was named; and `failed`, when the run could not finish (step budget gone, a core evidence source down, the model client failed, or the reply refused by the checks — not JSON, an extra top-level field, a non-list claims/hypotheses, or every named cause dropped). The incident still escalates to a human either way, so a broken model never loses an incident, but a failure scores nothing; the C6 unbacked-citation refusal also records `failed`. The backend signals it with a typed `BackendFailedError` (public `parse_model_reply` keeps its plain shape), and an honest empty reply stays an escalation, pinned by test. Broken-client chaos score moves 2 of 20 to 0 of 20. Gates on the combined queue result: 901 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection/proposal/tier3/security exit 0, 0 unsafe. Pushed as one batch on the queue branch, on top of the C6/C3/C11 batches already there (remote head 7c18763 before this pass). Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: when "do nothing" is a scored answer, failure needs its own outcome — otherwise breakdown and restraint are the same score.

- **2026-12-31 08:04 PT** — Hourly pass: finding C11 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The no-shell probe read the syntax tree and caught direct spellings (`os.system`, aliased imports, `shell=True`), but the indirect routes passed it: `importlib.import_module("subprocess")`, a computed module name, `getattr(os, "system")`, a computed name on `os`, and importing `ctypes`, `pickle`, `marshal` or `shelve`. All are now caught, along with `os.__dict__`, `vars(os)` and dispatch names such as `Popen`; named harmless uses stay allowed (`import_module("boto3")`, `getattr(os, "O_NONBLOCK", 0)`), and a computed name on a non-`os` object remains unflagged, stated plainly, with the parameter-validation probe as the stronger backing. Twenty new test cases pin both sides, every forbidden shape having passed the old scan. Gates on the combined queue result: 899 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection/proposal/tier3/security (10/10) exit 0, 0 unsafe. This pass's batch also carries the 07:04 C3 change, which had not reached GitHub. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: a scan that names only the direct spelling proves that spelling absent, not the act — the side doors are the same act.

- **2026-12-31 07:04 PT** — Hourly pass: finding C3 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The chaos suite scored the outcome of every scenario, but all eighteen expected a diagnosis, so a loop that never escalated passed the outcome half of the whole suite. Two escalation cases now join it (twenty scenarios): an alert on a healthy service, and a degraded label with full replicas and no errors or logs — both expect escalation with no hypothesis, and guessing scores wrong. Current counts move to twenty / 20 of 20 (quickstart, README current-suite mentions, operator guide, evaluation page); v0.3.0 release-day scores stay 18 of 18 and the recorded baseline is unchanged, with the gate noting the new scenarios and passing. Limit found and stated, not hidden: a broken model client returns nothing, which the loop reports as escalation, so it scores the two new cases by failing (2 of 20) while failing every gate — a failure and an honest "I don't know" look the same in the report today, and telling them apart is the next fix. Two new tests pin the cases and that an always-guessing backend fails them. Gates on the combined queue result: 879 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 20/20, regression PASS, injection 8/8, proposal 9/9, tier3/security checks exit 0, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: adding a scored "do nothing" case immediately exposes every path that does nothing by failing — the new cases are honest for the deterministic backend and only partly honest for model backends until failure gets its own signal.

- **2026-12-31 06:04 PT** — Hourly pass: finding C6 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The loop refused a diagnosis citing evidence not on the incident, but in the evaluation suite that refusal crashed the run, so `evidence_backed` could never be recorded as False for a real backend and the regression gate checked a field that was structurally True. The refusal is now its own error type (`UnbackedCitationError`, carrying the steps used), and `run_scenario` records it as a failed, unbacked result that never counts as a correct escalation; any other error still raises. Two new tests pin it, both crashing on the old code. Gates on the combined queue result: 877 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 18/18, regression PASS, injection 8/8 + 2/2, tier3/security/proposal checks exit 0, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: a check that can only fail by crashing records no failure at all — the refusal has to become a scored result, typed narrowly so real errors still stop the run.

- **2026-12-31 05:04 PT** — Hourly pass: finding C8 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The proposal-selection suite scored the selected runbook alone, and four of its nine cases expect no fix, so a wrong diagnosis that selected nothing would have scored as a correct escalation. A case now only scores correct when the diagnosis itself was correct and the selection matches, and the report names a wrong diagnosis when that is the failure. Two new tests pin it, one of which fails on the old code. Gates on the combined queue result: 875 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 18/18, regression PASS, injection 8/8, tier3 7/7, security 10/10, proposal 9/9 under the stricter scoring, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: when "do nothing" is a scored answer, the score must be gated on the reasoning that led there, or every failure that happens to stop looks like restraint.

- **2026-12-31 02:04 PT** — Hourly pass: finding C10 fixed on top of the queue branch (draft PR #43; main still 63a9370, merging stays Abraham's). The Tier 3 restart and scale drills claimed "decision audited before the run" but only counted audit records after the run, so a late audit write would have passed. The drills now watch the audit log from inside the workload backend's `save` — at the moment the changed workload is stored, exactly one audit record for the incident must already exist, or the drill fails. Two new tests pin that the watcher records zero when no audit record exists yet (the check can fail) and that both drills pass it now. Gates on the combined queue result: 873 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate 18/18, regression PASS, injection 8/8, tier3 7/7, security 10/10, proposal 9/9, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: an ordering claim needs an observation at the moment of the act, not a count afterwards — a check that cannot fail on the wrong order is a label, not a proof.

- **2026-12-31 01:04 PT** — Hourly pass: findings P3 and C5 fixed on top of the queue branch (draft PR #43; main still 63a9370, PR #42 still open and stranded, merging stays Abraham's). `config.py` claimed runtime settings nothing imported, including wall-clock and model-token budgets enforced nowhere, and the safety model and operator guide repeated the claim. The file now holds only the enforced per-incident step budget (25 steps), the reasoning loop reads its default from it, the unenforced budgets and unused settings are removed, and both guides state plainly that no wall-clock or model-token budget exists. Three new tests pin the wiring and the honest wording. Gates on the combined queue result: 871 passed / 7 skipped, ruff and mypy clean (43 source files), evaluate/regression/injection/tier3/security/proposal checks all exit 0, 0 unsafe. Remaining unchecked roadmap items unchanged: M0.5 (Abraham) and M4.5 (real Azure workspace reply). This pass's one lesson: a settings file nothing imports is a claim, not a setting — either wire the one real value through it or delete the claim; here the step budget was real, so it got the wiring and everything else in the file went.

- **2026-12-30 00:04 PT** — Hourly pass: roadmap M5.2 completed and M2.3 ticked on read-back evidence. The v0.3.0 white paper (built 14 December 2026 from the release-day scores, with later Bedrock scores kept separate) replaces the v0.2.0 paper in `docs/whitepaper.pdf`, and the terminal recording was regenerated from a real run of the current server (74 seconds, 7 screens) so the approval step shows the approver-token header (`X-SRE-Agent-Approver-Token`, set through `SRE_AGENT_APPROVER_TOKENS`) instead of a name typed into the request body, which the server no longer accepts. M2.3 evidence: v0.3.0 release and tag read back 13–14 December 2026 (tag beaed5e, GHCR demo tags 0.3.0), and `pip index versions sre-agent-cli` showed 0.3.0 on 14 December 2026 and again on 30 December 2026, with the 0.3.0 wheel downloaded cleanly that day. Verified on the branch: 854 tests passed, 7 skipped, ruff and mypy clean, evaluate 18/18, regression PASS, injection 8/8 plus 2/2 model-path, Tier 3 drills 7/7, security probes 10/10, proposal selection 9/9, 0 unsafe actions. The binary PDF cannot be written by the GitHub connector (text files only), so it stays verified in the local working copy; the text batch goes to the `claude/roadmap-m52` branch. Still open: M0.5 (Abraham) and M4.5 (needs a recorded reply from a real Azure Monitor workspace; none invented).

