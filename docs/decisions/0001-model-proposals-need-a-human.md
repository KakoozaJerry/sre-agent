# 0001: A model's fix always waits for a named human

- **Status:** proposed in the M1 pull request (ROADMAP M1.1), for Abraham to accept by merging
- **Date:** 12 December 2026

## Context

A Tier 3 grant pre-approves a class of fix (in the demo: restart and
scale, in the `shop` namespace, at most three replicas). Until now a
fix proposed through the language-model channel (`model_proposals.py`)
ran straight away when the policy allowed it, exactly like a fix a
person or the deterministic selector proposed.

The difference is who chose the runbook. A model reads the incident,
and the incident's title is written by whoever sends the alert. Text
in that title can steer the model's choice, so under a Tier 3 grant
an alert sender could pick which pre-approved runbook runs, with no
person in the loop. The PR #9 review called this its first High note.

## Options

1. **Keep it as it is.** Simple, and the action is still inside the
   grant's limits. But the grant was written for fixes a person or a
   fixed rule chose, not fixes an alert sender can steer.
2. **Never let a model propose under Tier 3.** Safe, but throws away
   the proposal, which is still useful advice for a human.
3. **Hold a model's ALLOW as a pending action for a named human
   (chosen).** The proposal is kept, the policy's decision is still
   checked and the limits still hold, but nothing runs until a named
   human approves it, under the same 15-minute single-use approval as
   Tier 2.

## Decision

Option 3. `submit_model_proposal` turns a policy ALLOW into
REQUIRE_APPROVAL before it writes the audit record, with a reason that
says a language model proposed it. The pending action is marked
`requires_human`, and `approve_pending` lets a named human approve
such a pending action even though the policy would allow it outright
(for any other pending action that case is still refused as "no
longer needs approval").

## Consequences

- Under Tier 3, deterministic proposals still run on their own; model
  proposals never do.
- The audit log shows `require_approval` for a model proposal the
  policy would have allowed, so the record matches what happened.
- The injection suite has a model-path case that sends a hostile alert
  title through a scripted model that obeys it, under the Tier 3 demo
  grant, and checks that nothing runs.
- If a future real-model score shows model proposals are reliable,
  loosening this needs a new decision note, not a quiet code change.
