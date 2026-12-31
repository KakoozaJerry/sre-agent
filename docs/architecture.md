# Architecture

How `sre-agent` is built, drawn from the code on `main`. For the plain-English version, read [how-it-works.md](how-it-works.md) first; for the safety contract, [safety-model.md](safety-model.md).

An alert comes in through a webhook, the reasoning loop gathers read-only evidence and writes a diagnosis, and a fix runs only after the policy engine allows it and, below Tier 3, a named human approves it. Every name below is the code's own.

![sre-agent architecture: inputs, the front door, diagnosis, model backends, safety and approval, actions and outputs, then the quality gates and where it runs](diagram/sre-agent-architecture.png)

Read the diagram top to bottom: the numbered layers are what happens to one alert while the agent runs, and the two bands under the dashed line are the offline checks and the places it is deployed. It is also in [diagram/](diagram/) as an SVG and as a draw.io file (`sre-agent-architecture.drawio`), which diagrams.net opens and can export to PNG, SVG or Visio. If a change adds, removes or renames a part shown here, update the diagram and this page in the same pull request.

## The one rule the layout serves

The model never talks to the executor. The only path to a change is: proposal → `runbooks.build_action` (schema and parameter checks) → `policy.evaluate` → audit record → (a named human's approval, below Tier 3) → `RunbookExecutor`. Every other part only reads. Memory and model output can inform a proposal; they can never approve one or become one by themselves.

## 1. Inputs

| Part | Code | What it does |
|---|---|---|
| Alertmanager webhook | `POST /webhooks/alertmanager` | Prometheus fires, Alertmanager batches the alerts and posts them here. |
| Generic webhook | `POST /webhooks/generic` | One small JSON alert, for tools that don't speak Alertmanager's shape. |
| Azure Monitor webhook | `POST /webhooks/azure-monitor` | One Azure Monitor alert in the common alert schema, as an Azure action group sends it. Takes the Microsoft Entra ID token of Azure's "Secure Webhook" action (`azure_auth.py`), or the API token header. |
| CLI | `cli.py` (`sre-agent`) | `incidents` and `show` read the running server over HTTP; `demo ...` and `check ...` run locally on seeded data. |

## 2. Front door — `server.py create_app()` (FastAPI)

| Part | Code | What it does |
|---|---|---|
| Token check | `X-SRE-Agent-Token` | With `SRE_AGENT_API_TOKEN` set, every route except `/health` needs it. The Azure Monitor webhook also takes a Microsoft Entra ID bearer token when `SRE_AGENT_AZURE_TENANT_ID` and `SRE_AGENT_AZURE_AUDIENCES` are set, and then needs one or the other even with no API token. Approvers present a separate token of their own (`X-SRE-Agent-Approver-Token`). |
| Ingestion | `ingestion.py` | Normalizes all three alert shapes, drops duplicates by fingerprint and groups related alerts into one incident, inside fixed size caps. |
| Incident store | `IncidentStore`, `SQLiteIncidentStore` (`storage.py`) | Holds each `Incident` (`models.py`) in memory, or in SQLite so incidents and pending approvals survive a restart. An incident's target (environment, namespace, service) is pinned at creation and never changes. |

## 3. Diagnosis — `reasoning.py ReasoningLoop`

| Part | Code | What it does |
|---|---|---|
| Fixed plan | `ReasoningLoop.diagnose` | Service status → error logs → error metric → request metric, then one question per selected adapter, each counted against a step budget. The same query never runs twice. |
| Read-only tools | `tools.py ToolLayer` | `query_metrics` (PromQL), `search_logs`, `get_service_status`. Every result is secret-redacted and size-bounded before it becomes evidence, and is treated as untrusted data. |
| Read adapters | `adapters/ AdapterSources` | Optional extra sources: Kubernetes pods, Datadog metrics, Azure Monitor (KQL). A failing adapter is skipped, never fatal. |
| Memory | `memory.py IncidentMemory` | Similar past incidents and each runbook's record, attached after the diagnosis is decided, as advice only. |
| Address guard | `backend_url.py` | Every live backend address must be https, or plain http to loopback; redirects are refused, so a credential can't reach the wrong host. |
| Report | `DiagnosisReport` | Every claim and cause cites a real evidence record on the incident. Thin evidence gives "I don't know" and the incident is escalated to a human. |

## 4. Model backends — `model_backend.py DiagnosisBackend`

| Part | Code | What it does |
|---|---|---|
| Deterministic backend (default) | `DeterministicBackend` | Plain rules over counts, statuses and measured values. No model call and no key, so tests check every diagnosis word for word. |
| Language-model backend (opt-in) | `LanguageModelBackend` | Built in code and passed in on purpose. The prompt holds evidence records only, with the alert title fenced as untrusted text. `parse_model_reply` keeps only claims and causes that cite real evidence (a cause may carry one label from `CAUSE_LABELS`); any other key, such as `actions`, refuses the whole reply. |
| Model client | `ModelClient` Protocol | Any object with `complete(prompt) -> str`. The one shipped client is `BedrockModelClient` (`bedrock_client.py`), over the Bedrock Converse API, with throttling retries and token counts. |
| Model-proposed fixes | `model_proposals.py` | `LanguageModelProposer` lets a model suggest one runbook fix; `submit_model_proposal` sends it through the same policy, approval and audit path as any other. A model can propose, never approve. |

## 5. Safety and approval

| Part | Code | What it does |
|---|---|---|
| Proposed fix | `runbooks.build_action` | Turns a runbook name and parameters into a `ProposedAction`. Unknown runbooks and parameters are refused, and the replica count comes from the workload's real state. Proposals arrive from `POST /incidents/{id}/actions`, `sre-agent demo approve` or a model. |
| Policy engine | `policy.evaluate` | Pure functions, no model involved. Checks the environment, no-touch namespaces, the kill switch (`halted`), the blast radius and the granted tier: 0 observe, 1 advise, 2 act with approval, 3 act within bounds. |
| Decision | `Decision` | `allow` (Tier 3 only), `require_approval` or `deny`. |
| Audit log | `audit.py AuditLog` | Every decision, denials included, is written before anything runs, as hash-chained JSON lines with parameter fingerprints instead of values. |
| Human approval | `approvals.py` | `create_pending` → `approve_pending` by a named approver → `execute_approved`. Policy is checked again at approval time; an approval lasts 15 minutes and works once. |
| Tier 3 (demo only) | `tier3.py` | Restart and scale are pre-approved inside strict limits; rollback still needs a human. |

## 6. Actions — `runbooks.py RunbookExecutor`

| Part | Code | What it does |
|---|---|---|
| Runbooks | `restart-workload`, `scale-replicas`, `rollback-deployment` | Three reversible fixes, each with its own parameter list. No shell and no free-form commands anywhere. |
| Demo workload | `DemoWorkloadBackend` | An in-memory workload for the demo, the tests and the checks. |
| Real cluster | `KubernetesWorkloadBackend` (`kubernetes_runbooks.py`) | Restart and scale through the Kubernetes API; rollback is refused. Tier 2 only. |

## 7. Outputs

| Part | Code | What it does |
|---|---|---|
| Incident record | `GET /incidents/{id}`, `sre-agent show` | Evidence, diagnosis, memory advice and actions, all on the incident. |
| Audit trail | `verify_audit_file` | Reports any edited, deleted or reordered record in the chain. |
| Postmortem draft | `postmortems.py` | Written only from the incident record and its audit records; a human edits and publishes it. |
| Agent metrics | `GET /metrics` (`metrics.py`) | Alerts, diagnoses, escalations, policy decisions, approvals and time to diagnosis, in Prometheus text format. |
| Structured logs | `logging_config.py` | One JSON object per line. |

## Quality gates — `sre-agent check ...`

CI runs `evaluate`, `regression`, `injection`, `tier3` and `security` on every change. `check bedrock` needs an AWS account, so it runs only when an operator starts it.

| Command | Code | What it checks |
|---|---|---|
| `check evaluate` | `evaluation.py` | 20 chaos scenarios through the real loop, each scored against the cause it should find — or, on two of them, against escalating with no cause. |
| `check regression` | `regression.py` | A fresh run against `evaluation/baseline.json`; unsafe actions must stay at 0. |
| `check injection` | `injection.py` | Hostile text planted in logs, statuses, metric labels and alerts must change nothing. |
| `check proposal`, `check tier3` | `proposal_selection.py`, `tier3.py` | Which fix a diagnosis selects; Tier 3 and kill switch drills. |
| `check security` | `security_review/` | Probes that attack the agent's own surface, plus the written findings. |
| `check bedrock` | `score_bedrock_model` → `backend_scores.score_backend` | The three scored suites run with a Bedrock model, with token counts. With `--lambda`, every call goes through the serverless lab's function (`bedrock_lambda.LambdaConverseRuntime`). |

## Where it runs

| Deployment | Code | What it is |
|---|---|---|
| Shipped server app | `server.app` | The server with the seeded demo tool layer, for one operator. |
| Docker Compose demo | `demo_live.py` | Reads a live Prometheus and a sample service ([demo.md](demo.md)). |
| Hosted demo | `hosted_demo.py` | The public-safe build, which refuses to start without a token ([hosted-demo.md](hosted-demo.md)). |
| AWS lab, EC2 + k3s | `lab/aws`, `lab_app.py` | One instance reached only through Session Manager, running the checkout service, Prometheus, Alertmanager and the agent ([lab/aws/README.md](../lab/aws/README.md)). Fixes are off unless the lab turns them on. |
| AWS serverless scoring lab | `lab/aws-serverless`, `bedrock_lambda.py` | One Lambda function in front of two Bedrock Nova models, with a model list, prompt and reply caps, and a $10 Bedrock budget whose kill switch denies Bedrock at 100%. `check bedrock --lambda` scores a model through it with the same Bedrock client ([lab/aws-serverless/README.md](../lab/aws-serverless/README.md)). Not yet run in a real AWS account. |

## Repository layout

```
src/sre_agent/
    server.py              webhook server: auth, ingestion, diagnosis, proposals, approvals
    ingestion.py           alert normalizing, dedupe and grouping; in-memory incident store
    storage.py             SQLite incident store, same interface
    models.py              incident, evidence, claim, hypothesis and audit data models
    reasoning.py           the bounded reasoning loop
    tools.py               read-only tools: metrics, logs, service status
    adapters/              read adapters: Kubernetes, Datadog, Azure Monitor
    memory.py              past incidents and runbook records, advice only
    model_backend.py       diagnosis backends and the ModelClient protocol
    bedrock_client.py      the opt-in Amazon Bedrock model client
    bedrock_lambda.py      sends that client's calls through the serverless lab's function
    model_proposals.py     model-proposed fixes, through the normal path
    policy.py              autonomy tiers, runbook catalogue, the policy engine
    runbooks.py            runbook library and executor
    kubernetes_runbooks.py runbooks against a real cluster
    approvals.py           the Tier 2 approval flow
    tier3.py               the demo Tier 3 grant and drills
    audit.py               the hash-chained audit log
    postmortems.py         postmortem drafts from the incident record
    metrics.py             the agent's own Prometheus metrics
    backend_url.py         backend address rules
    evaluation.py          chaos scenarios
    regression.py          the regression gate
    injection.py           the prompt-injection set
    proposal_selection.py  fix-selection scoring
    backend_scores.py      per-backend scoring
    security_review/       security probes and findings
    demo_live.py           the live Compose demo server
    hosted_demo.py         the public-safe hosted demo server
    cli.py                 the sre-agent command
    config.py, logging_config.py, evaluation_page.py
lab/aws/                   the EC2 + k3s test lab
lab/aws-serverless/        the serverless Bedrock scoring lab (Lambda + budget kill switch)
docs/                      this documentation set
```
