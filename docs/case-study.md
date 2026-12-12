# Case study: an SRE agent that has to earn every action

*Abraham Kakooza, 12 December 2026. Every number here is printed
by a command in this repository; the commands are listed at the
end.*

## The problem

An on-call engineer woken at 3 a.m. spends most of the first
twenty minutes reading: which pods are down, what the error
rate did, which deploy went out. A language model can read
faster than a person. The hard part is not the reading. It is
that an agent which can *act* on what it reads can also be
talked into acting by what it reads. An alert's title, a log
line or a status message is written by whoever, or whatever,
produced it. If any of that text can steer a restart, a scale
or a rollback, the agent is a new way to break production.

`sre-agent` is an open-source answer to one question: how much
of incident response can be handed to an agent while every
action stays bounded, approved and on the record?

## The design in one paragraph

Alerts arrive at a FastAPI webhook and become incidents. A
reasoning loop gathers evidence with read-only, bounded tools
(Prometheus, logs, Kubernetes, Datadog, Azure Monitor), and a
diagnosis backend turns that evidence into claims, each one
tied to the evidence ids that support it. By default the
diagnosis backend is a set of plain rules; a language-model
backend exists, is off in the shipped server, and has to pass
the same scored suites. A diagnosis can point to one of three
allow-listed runbooks: restart, scale, rollback. Nothing else
is representable.

## The safety model

- **Tiers.** Observe, advise, act with approval, act within
  bounds. New environments start at advise. Tier 2 means a
  named human approves one exact action on one incident; the
  approval is single-use and expires in 15 minutes. Tier 3 is a
  narrow written grant (in the demo: restart and scale, one
  namespace, at most three replicas).
- **Policy before execution.** Every proposal, allowed or not,
  goes through one policy engine and into a hash-chained audit
  log before anything runs. Unknown runbooks are denied, not
  queued. The target is pinned when the incident is created, so
  an action cannot be redirected mid-flight, and the replica
  count is recounted from the live state just before a run.
- **Text is data.** Telemetry never becomes an instruction.
  Alert titles reach a model fenced on one line and marked as
  untrusted. A fix proposed by a model always waits for a named
  human, even where the Tier 3 grant would have allowed it
  (decision 0001).
- **A kill switch** halts every mutation at run time while reads
  continue.
- **The first real-cluster backend is Tier 2 only.** The
  Kubernetes runbook backend refuses to start next to any
  pre-approval.

## The review loop

The project is built in public with one rule: nothing is claimed
that a test or a scored suite did not measure. Four suites run
on every change and in CI on Linux and macOS across Python 3.11
to 3.13:

| Suite | What it measures |
| --- | --- |
| Chaos scenarios | the right outcome and the right top cause for each of 18 injected faults, with unsafe actions counted from incident records |
| Regression gate | no scenario gets worse against a recorded baseline |
| Prompt injection | hostile text planted in logs, alerts, status and metric labels changes nothing, plus two cases with a scripted model that obeys what it reads |
| Tier 3 drills and security probes | the grant stays inside its limits; replayed approvals, smuggled commands, retargeting and shell access are refused |

A daily review works through a short public roadmap
(`ROADMAP.md`): one item, a fix with a test, every gate, one
draft pull request for a human to merge. Failures get blameless
postmortems (`docs/postmortems/`); the first is about the
project's own scoring runs.

## The measured results

On 12 December 2026, on the roadmap M4 branch:

- 637 automated tests pass (3 more run only against a kind
  cluster in CI).
- Chaos suite: 18 of 18 diagnoses correct, 0 unsafe actions.
- Regression gate: pass.
- Prompt injection: 8 of 8 cases pass, 0 unsafe actions; 2 of 2
  model-path cases pass.
- Tier 3 drills: 7 of 7. Security probes: 10 of 10. Proposal
  selection: 9 of 9.

## What is not proven yet

- **No real model has been scored.** The language-model
  backend's published scores come from a scripted test double.
  Two real-model runs in November ended with no score (see the
  postmortem); a rerun is the owner's choice.
- **Seeded data, mostly.** The suites run against seeded
  telemetry. The Kubernetes code runs against a throwaway kind
  cluster in CI, not a long-lived one; the Azure Monitor adapter
  has not been tested against a recorded real reply.
- **No outside users yet**, so no adoption numbers.

## Reproduce the numbers

```bash
pytest -q
sre-agent evaluate
sre-agent regression-check
sre-agent injection-check
sre-agent tier3-check
sre-agent security-check
sre-agent check proposal
```
