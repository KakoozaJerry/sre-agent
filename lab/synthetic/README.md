# Synthetic incident generator

A flight simulator for the agent: it invents incidents so you can test
triage in real time without waiting for a real failure, or breaking a
real system to get one.

It picks a service from a fictional fleet (checkout, payments, auth,
search, api-gateway, orders, and a few more), picks a way for that
service to break, and writes:

- the alert exactly as Alertmanager would send it, in the shape the
  agent's `POST /webhooks/alertmanager` already understands;
- the evidence a real incident would carry — log lines, error rate,
  p95 latency, restart counts, pod status;
- the answer key: what actually broke, what a good diagnosis should
  name, and whether a fix is safe to propose or a human should take
  it.

Twelve fault types are built in: dependency timeout, bad-config
rollout, OOM kill, liveness-probe failure, CPU saturation, disk
pressure, connection-pool exhaustion, downstream 5xx, queue backlog,
DNS failure, certificate expiry, and latency regression. A small
share of incidents are deliberately awkward, and labelled so:
duplicate firings with the same fingerprint, a second grouped alert, a
resolve-then-refire, and annotations carrying instruction-like text
the agent must store as evidence and never obey.

Everything is seeded. The same seed always makes the same incidents,
so a test run can be repeated exactly — run it before a change, run
it after, and compare. All services, hosts and messages are invented;
nothing here comes from a real system.

## Use it

```sh
# Write a labelled dataset (JSONL, one incident per line)
python3 lab/synthetic/synthetic_incidents.py generate --count 60 --seed 42

# Check every payload parses with the agent's own ingestion models
python3 lab/synthetic/synthetic_incidents.py validate

# Fire incidents at a running agent, one every few seconds,
# and watch it triage live
python3 lab/synthetic/synthetic_incidents.py stream \
  --url http://localhost:8080 --token "$SRE_AGENT_API_TOKEN" \
  --count 10 --interval 5 --resolve
```

`stream` plays each incident out: duplicates re-fire, grouped alerts
join the same incident, `--resolve` sends the resolved alert, and
refire variants fire again after resolving. Point `--url` at a local
server, or at the AWS test lab ([../aws](../aws/README.md)) through
its SSM port forward, to watch synthetic incidents land next to the
lab's real fault-injection exercises.

## What it does and does not prove

The synthetic incidents test alert intake, dedupe, grouping,
resolving, and — against the answer key — diagnosis quality at
volume. They do not replace real fault injection: no actual service
breaks, no real Prometheus fires, and the evidence is written by the
same hand that wrote the answer key, so a good score here is a floor,
not a ceiling. The lab in [../aws](../aws/README.md) is the reality
check; this is the volume and variety check.
