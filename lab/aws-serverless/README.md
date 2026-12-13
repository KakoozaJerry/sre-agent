# Serverless Bedrock scoring lab

A second, smaller AWS lab for one job: **scoring real Amazon Bedrock
models against the agent's test sets** without running a server. It
is one Lambda function between your laptop and two Amazon Nova
models, with a $10 Bedrock budget that switches Bedrock off for the
function when it is spent. Nothing listens on a network and nothing
runs while you are not scoring, so it costs nothing when idle.

Use the [EC2 lab](../aws/README.md) to watch the agent diagnose a live
workload. Use this lab to measure how a real model does on the same
18 chaos scenarios, regression gate and injection set, and what each
run costs. It reruns the published benchmark in
[docs/evaluation.md](../../docs/evaluation.md) (eight models, five
runs each, 12 December 2026) with the same scorer and the same
700-token reply cap, so your numbers can be checked against those.

![Architecture of the serverless Bedrock scoring lab: your laptop invokes one Lambda function, which calls Amazon Nova through Bedrock, logs token counts to CloudWatch Logs and can keep scores in a private S3 bucket, with an AWS Budgets kill switch on the function's role](diagram/sre-agent-aws-serverless-lab-architecture.png)

The diagram shows everything `terraform/` creates, using the official
AWS Architecture Icons. It is also in [diagram/](diagram/) as an SVG
and as a draw.io file, which diagrams.net opens and can export to
Visio (File > Export as > VSDX). If you change the Terraform, update
the diagram in the same pull request.

```
your laptop ──lambda invoke──▶ Lambda bedrock-test-lab ──Converse──▶ Amazon Nova (US inference profile)
  sre-agent check bedrock          ├─ CloudWatch Logs: token counts only, 14 days
    --lambda bedrock-test-lab      └─ S3 (off by default): counts and scores, 90 days
AWS Budgets ($10/month, Bedrock only) ──at 100%──▶ deny-all-Bedrock policy on the function's role
```

The scoring logic, retries and token counting stay in the agent's
Bedrock client (`sre_agent.bedrock_client`) on your laptop. The
function is a thin, checked proxy for Bedrock's Converse call: it
refuses any model not on its list, refuses prompts over 12,000
characters, caps replies at 700 tokens, and never logs or stores a
prompt or a reply.

## What it costs

Prices for us-west-2, read from the AWS Price List API on
12 December 2026. Check current prices before you rely on them.

| Item | Price |
|---|---|
| Amazon Nova Lite (`us.amazon.nova-lite-v1:0`) | $0.06 per 1M input tokens, $0.24 per 1M output tokens |
| Amazon Nova 2 Lite (`us.amazon.nova-2-lite-v1:0`) | $0.33 per 1M input tokens, $2.75 per 1M output tokens |
| Lambda (arm64) | $0.0000133334 per GB-second, $0.20 per 1M requests |
| CloudWatch Logs, S3 | a few cents a year at this volume |
| AWS Budgets with one budget action | free (the first 62 action-enabled budget-days each month are free) |

One scoring run sends 24 prompts. The longest is about 2,400
characters, so the 12,000-character cap leaves plenty of room. The
token counts below were measured in the published runs on
12 December 2026 (five runs per model, called directly, not through
this function; `evaluation/bedrock-2026-12-12/repeat-summary.json`).

| One full scoring run | Tokens in / out (mean) | Cost |
|---|---|---|
| Nova Lite | about 18,000 / 6,700 | **about $0.003** |
| Nova 2 Lite | about 15,900 / 7,300 | **about $0.025** |
| Lambda (24 calls, at most 10 s each) | | under $0.001 |
| **Idle** | | **$0** |

So $10 a month covers about 400 Nova 2 Lite runs, or a few thousand
Nova Lite runs. Even with every reply at the 700-token cap, a run
stays under $0.06 on Nova 2 Lite. The worst case is a loop that calls the function as fast
as it can: with concurrency 2, full-size prompts and Nova 2 Lite, that
is roughly **$7 an hour**. The budget's kill switch stops it, but only
once AWS Budgets has seen the spend, which can take several hours
(see below).

## Prerequisites

- An AWS account and credentials that can create Lambda, IAM, S3,
  CloudWatch Logs and Budgets resources.
- [Terraform](https://developer.hashicorp.com/terraform/install) 1.6 or newer, and the AWS CLI.
- Access to the two Nova models in the Bedrock console, if your
  account asks for it.
- The agent with its Bedrock extra, on your laptop:

  ```sh
  pip install -e ".[bedrock]"
  ```

## Set it up

```sh
cd lab/aws-serverless/terraform
cp terraform.tfvars.example terraform.tfvars   # set budget_email
terraform init
terraform apply
```

Then let your laptop's IAM user or role invoke the function, and
nothing else in the lab:

```sh
aws iam attach-user-policy --user-name <your user> \
  --policy-arn "$(terraform output -raw invoker_policy_arn)"
```

(Use `attach-role-policy --role-name` if you sign in with a role.)

If `terraform apply` fails on the reserved concurrency, your account's
Lambda concurrency limit is still the new-account 10. Set
`reserved_concurrency = -1` in `terraform.tfvars` and apply again; the
budget still applies, but the function is then limited only by the
account.

Before the first run, check that the inference profile ids exist in
your account and Region:

```sh
aws bedrock list-inference-profiles --region us-west-2 \
  --query "inferenceProfileSummaries[?contains(inferenceProfileId, 'nova')].inferenceProfileId"
```

## Score a model

From the repository root:

```sh
sre-agent check bedrock --lambda bedrock-test-lab --region us-west-2 \
  --model-id us.amazon.nova-lite-v1:0 --input-price 0.06 --output-price 0.24
```

(`terraform output -raw score_nova_lite` prints the same command.) For
Nova 2 Lite use `--model-id us.amazon.nova-2-lite-v1:0 --input-price
0.33 --output-price 2.75`.

The run is the same as `sre-agent check bedrock` without `--lambda`:
it scores the model on the 18 chaos scenarios, the regression gate and
the injection set, prints the tokens Bedrock reported and the cost at
the prices you gave, and writes each step to `evaluation/runs/` as it
goes. With `--lambda`, each call goes through the function, replies
default to the function's 700-token cap, and your laptop needs only
`lambda:InvokeFunction`, not Bedrock rights.

To rerun one of the other six published models, add its id to
`allowed_model_ids` in `terraform.tfvars` (for example
`"qwen.qwen3-32b-v1:0"`), apply, and pass the same id and its prices.
The function's role is widened to exactly the ids on that list.

The `us.` model ids are US cross-region inference profiles: Bedrock
may serve a call in us-east-1, us-east-2 or us-west-2. Your prompts
stay in the US.

## Results bucket (optional)

Set `enable_results_bucket = true` to keep, for 90 days, one small
JSON file per call (model, token counts, latency, stop reason) and
the run's scores in `runs/<run id>/scores.json`. The bucket is
private, encrypted, refuses plain HTTP, and holds no prompt or reply:
the function only accepts numbers and short ids for scores.
`terraform output results_bucket` names it.

## The budget and its kill switch

Terraform creates a monthly AWS budget, filtered to Amazon Bedrock
only, that emails `budget_email` at 50%, 80% and 100% of actual spend.
At 100%, a budget action attaches a policy that denies every Bedrock
call to the function's role, so the lab stops spending. Two things to
know:

- **It is slow.** AWS Budgets updates its spend data a few times a
  day, so the switch can fire hours after the money is spent. The
  function's caps and its concurrency of 2 are the first guard; the
  budget is the backstop.
- **It covers the function only.** If you call Bedrock directly from
  your laptop (`sre-agent check bedrock` without `--lambda`), that
  spend counts towards the budget, but the switch does not block it.

To turn Bedrock back on after the switch fires (next month, or after
you raise `bedrock_budget_usd`), run what `terraform output
kill_switch_reset` prints.

## Tear it down

```sh
cd lab/aws-serverless/terraform
terraform destroy
```

That removes everything the lab created, the budget, the bucket and
its files included. Detach the invoker policy from your user first if
Terraform reports it is still attached.

## How this differs from the design it came from

The lab follows the "Amazon Bedrock test lab" design (us-west-2,
Python 3.13, 256 MB, 60 s, concurrency 2, the two Nova models, the
caps, 14-day logs, an optional 90-day bucket, a $10 Bedrock-only
budget with a deny policy at 100%, and none of VPC, NAT, EC2, API
Gateway, a function URL, DynamoDB, a Knowledge Base, OpenSearch,
provisioned throughput or Guardrails). Where it differs, and why:

- **The agent's Bedrock client runs on your laptop, not in the
  function.** The client depends on pydantic, whose compiled parts
  need a separate build step to package for Lambda. Keeping the
  function to the Python standard library and the boto3 that
  Lambda provides means no build step and nothing to keep in step. The
  client still drives every call, through the function.
- **arm64 instead of x86.** The same code, about 20% cheaper.
- **Reserved concurrency can be turned off** (`-1`), because new AWS
  accounts cannot reserve any.
- **An invoker policy is created for you to attach.** Terraform does
  not change your own user.
- **Async retries are 0,** so a failed call is never repeated by
  Lambda behind your back. The agent's client retries throttling
  itself.
- **Bedrock's error messages are not passed back,** only their codes,
  because a message can quote the prompt.
- **The bucket can be destroyed with its files,** since it holds only
  counts and scores.

## Security notes

- Nothing listens on a network: the function has no URL and no API
  Gateway, and only principals with the invoker policy can call it.
- The function's role can invoke only the listed models' inference
  profiles (and their foundation models through those profiles),
  write its own log group, and put objects under `runs/` in its own
  bucket.
- AWS Budgets can attach and detach only the deny policy, only on the
  function's role.

This lab has been checked with `terraform validate` and unit tests
with fake AWS clients. It has not been run in a real AWS account yet.
