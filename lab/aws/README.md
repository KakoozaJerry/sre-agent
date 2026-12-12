# AWS test lab

A small, cheap lab in your own AWS account where the agent watches a
real workload, gets real alerts, and diagnoses faults you inject. It
runs on **one EC2 instance** with a single-node Kubernetes (k3s), the
repository's checkout service, a load generator, Prometheus,
Alertmanager and the agent. Nothing listens on a public port: you
reach the instance through AWS Systems Manager Session Manager.

The agent has **no AWS integration** (no CloudWatch, no EC2 or EKS
reads), so the lab gives it the signals it does read today:
Prometheus metrics, the checkout service's own logs, Kubernetes pod
status, and Alertmanager webhooks. The agent itself needs no AWS
permissions.

![Architecture of the AWS test lab: one EC2 instance in its own VPC, reached only through Session Manager, running k3s with the checkout service and load generator, Prometheus and Alertmanager, and the agent on the host](diagram/sre-agent-aws-lab-architecture.png)

The diagram shows everything `terraform/` creates, using the official
AWS Architecture Icons; the numbers follow one test run. It is also in
[diagram/](diagram/) as an SVG and as a draw.io file
(`sre-agent-aws-lab-architecture.drawio`), which diagrams.net opens and
can export to Visio (File > Export as > VSDX). If you change the
Terraform, update the diagram in the same pull request.

The same layout in text:

```
your laptop ──SSM port forward──▶ EC2 (no inbound ports)
                                   ├─ k3s: shop/checkout, shop/loadgen
                                   ├─ Prometheus 127.0.0.1:9090 ─▶ Alertmanager 127.0.0.1:9093
                                   └─ sre-agent 127.0.0.1:8080 ◀─ alert webhooks
                                        ├─ reads Prometheus
                                        ├─ reads checkout logs (port-forward, 127.0.0.1:18000)
                                        └─ reads pods (kubectl proxy, read-only identity, 127.0.0.1:8001)
```

## What it costs

Approximate on-demand prices for us-west-2, read from the AWS Price
List API on 12 December 2026. Check current prices before you rely on
them.

| Item | Price | t3.small lab |
|---|---|---|
| EC2 t3.small (Linux) | $0.0208/hour | |
| Public IPv4 address | $0.005/hour | |
| 20 GB gp3 disk | $0.08/GB-month | $1.60/month |
| Session Manager, Budgets alerts | free | |
| **Running** | | **about $0.03/hour, $0.67/day, $20/month** |
| **Stopped** | | **about $1.60/month** (disk only) |
| One 3-hour test session | | **about $0.09** |

t3.medium (4 GiB) roughly doubles the running cost: about $0.05/hour.
The instance runs in standard CPU-credit mode, so a CPU fault cannot
add "unlimited" credit charges. It **stops itself 4 hours after each
boot** (`auto_stop_hours`), and Terraform creates a monthly budget
(default $10) that emails you at 50% and 80% of actual spend and when
the forecast passes 100%.

## Prerequisites

- An AWS account and credentials that can create VPC, EC2, IAM and
  Budgets resources.
- [Terraform](https://developer.hashicorp.com/terraform/install) 1.6 or newer.
- The [AWS CLI](https://docs.aws.amazon.com/cli/latest/userguide/getting-started-install.html)
  and the [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html).

## Set it up

```sh
cd lab/aws/terraform
cp terraform.tfvars.example terraform.tfvars   # set budget_email
terraform init
terraform apply
```

AWS emails `budget_email` once to confirm the budget alerts. The
instance sets itself up on first boot, which takes about 5 minutes.
Then:

```sh
$(terraform output -raw connect)     # a shell on the instance
sudo lab.sh status                   # pods, services, agent health
```

The setup log is `/var/log/sre-agent-lab-setup.log`. To use the API
or Prometheus from your laptop, run `$(terraform output -raw forward_agent)`
(agent on http://localhost:8080) or `forward_prometheus` (port 9090)
in another terminal.

## Run the exercises

Each exercise injects one fault. Wait for the alert, then read what
the agent made of it:

```sh
sudo lab.sh fault dependency-timeout
sleep 30
sudo lab.sh incidents
sudo lab.sh show <incident-id>
sudo lab.sh reset                    # undo every fault
```

| Fault | What breaks | Alert | What the agent should do |
|---|---|---|---|
| `dependency-timeout` | checkout's dependency times out; errors climb, health fails | HighErrorRate | Diagnose "a call that checkout depends on is timing out" from the error logs and error metric. With fixes on, propose `restart-workload`. |
| `bad-config` | a rollout sets `PORT=not-a-port`; the new pod crash-loops | CheckoutDown | Diagnose "a pod for checkout is not fully ready". It cannot name the bad setting: it does not read container output. Rollback stays with a human. |
| `memory-limit` | a rollout sets a 6Mi memory limit; the new pod is OOM-killed | CheckoutDown | Same as `bad-config`: not-ready pod, cause not named, since it does not read Kubernetes termination reasons. |
| `liveness` | the liveness probe hits a path that 404s; the pod restarts | CheckoutRestarting | Usually escalate ("I don't know") with the restart count as evidence, or diagnose a not-ready pod if it catches one mid-restart. |
| `cpu` | CPU pinned for 5 minutes; a CheckoutSlow alert is sent by hand | CheckoutSlow | Escalate. No CPU metric reaches the agent, and saying so is the right answer. |

These outcomes come from the deterministic diagnosis backend run on
the same signals (see `tests/test_lab_aws.py`). A real cluster can
differ in timing.

## Let the agent fix things (optional)

The agent starts diagnose-only. To try the approval flow:

```sh
sudo lab.sh enable-fixes             # binds a role that may restart/scale checkout only
sudo lab.sh fault dependency-timeout
sudo lab.sh incidents
sudo lab.sh propose <incident-id> restart-workload
sudo lab.sh approvals <incident-id>
sudo lab.sh approve <incident-id> <pending-id>
sudo lab.sh disable-fixes
```

Every fix waits for a named human; `lab.sh approve` sends the lab's
approver token, recorded as `lab-approver`. Enabling or disabling
fixes restarts the agent, and incidents live in memory, so earlier
incidents are lost.

## Score a real model on Bedrock (optional)

The repository ships an opt-in Amazon Bedrock model client, so you
can score a real model with the lab's own AWS identity and no other
provider account. Set `enable_bedrock = true` in
`terraform.tfvars` and run `terraform apply`: that adds invoke-only
Bedrock rights to the instance role. Turn on access to the model in
the Bedrock console if your account asks for it. Then, on the
instance:

```sh
sudo /opt/sre-agent/.venv/bin/pip install -e "/opt/sre-agent[bedrock]"
cd /opt/sre-agent
sudo .venv/bin/sre-agent check bedrock --model-id <model-id> --region <lab region> \
  --input-price <USD per 1M input tokens> --output-price <USD per 1M output tokens>
```

The run scores the model on the 18 chaos scenarios, the regression
gate and the injection set, prints the tokens Bedrock reported and
the cost at the prices you gave, and writes each step to
`evaluation/runs/` as it goes. It is billed as Bedrock on-demand
usage on top of the lab's own cost. The operator guide's section
"Score a real model on Amazon Bedrock" has every flag. You can run
the same command from your laptop with your own credentials instead.

## Tear it down

```sh
cd lab/aws/terraform
terraform destroy
```

That removes everything the lab created, the budget included. To
pause instead, stop the instance in the EC2 console; a stopped lab
costs about $1.60 a month for its disk.

## What the agent cannot do on AWS today

- Read CloudWatch metrics, logs or alarms, or any AWS API (EC2, ECS,
  EKS, RDS). The lab feeds it Prometheus and Kubernetes instead.
- Read container stdout or Kubernetes events, so it cannot name why a
  pod crashed (bad config, OOM kill).
- See CPU or memory use.
- Roll back a Kubernetes deployment (refused by design); it can
  restart and scale, after approval.
- Keep incidents across a restart (they are held in memory).
- Diagnose live incidents with a real language model: the lab's
  agent uses the deterministic backend. A Bedrock model can be
  *scored* from the instance (below), but the server does not run
  one.

## Security notes

- The security group allows no inbound traffic; access is Session
  Manager only. IMDSv2 is required and the disk is encrypted.
- The agent, Prometheus and Alertmanager listen on 127.0.0.1 only.
  The webhook endpoints are unauthenticated, which is why they stay
  on loopback.
- The agent's Kubernetes identity can only read pods and deployments
  in the `shop` namespace. `lab.sh enable-fixes` adds patch rights on
  the checkout deployment alone; `disable-fixes` removes them.
- The instance role carries only `AmazonSSMManagedInstanceCore`, plus
  `bedrock:InvokeModel*` when `enable_bedrock` is true.
