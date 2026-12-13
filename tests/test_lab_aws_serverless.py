"""The serverless Bedrock scoring lab (lab/aws-serverless).

Nothing here touches AWS: Bedrock, Lambda and S3 are fakes. These
tests pin what the lab promises:

- the Lambda harness calls only the allowed models, enforces the
  prompt and reply caps, and never logs or stores prompt or reply
  text;
- the laptop side (``LambdaConverseRuntime``) lets the M4.8
  Bedrock client score a model through the harness, throttling
  retries included;
- the Terraform keeps its guard rails: no VPC, no public endpoint,
  a narrow role, 14-day logs, an optional private expiring bucket,
  and a Bedrock budget with a kill switch at 100%.
"""

from __future__ import annotations

import importlib.util
import io
import json
import re
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from sre_agent import cli
from sre_agent.backend_scores import BackendScores
from sre_agent.bedrock_client import (
    BedrockError,
    BedrockScoreRun,
    BedrockUsage,
    score_bedrock_model,
)
from sre_agent.bedrock_lambda import HarnessError, LambdaConverseRuntime, default_run_id
from sre_agent.regression import DEFAULT_BASELINE_PATH, load_baseline

REPO = Path(__file__).resolve().parents[1]
LAB = REPO / "lab" / "aws-serverless"
TF = LAB / "terraform"
SECRET_PROMPT = "checkout is failing; the secret evidence line is here"


def load_handler(monkeypatch: pytest.MonkeyPatch, **env: str) -> types.ModuleType:
    """Import the handler with a stub boto3 (the real one is not needed)."""
    monkeypatch.setitem(sys.modules, "boto3", types.SimpleNamespace(client=None))
    defaults = {
        "ALLOWED_MODEL_IDS": "us.amazon.nova-lite-v1:0,us.amazon.nova-2-lite-v1:0",
        "MAX_PROMPT_CHARS": "12000",
        "MAX_OUTPUT_TOKENS": "700",
        "RESULTS_BUCKET": "",
    }
    for key, value in {**defaults, **env}.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("lab_bedrock_handler", LAB / "lambda" / "handler.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ClientError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        super().__init__(message or code)
        self.response = {"Error": {"Code": code, "Message": message or code}}


class FakeBedrock:
    def __init__(self, text: str = '{"claims": [], "hypotheses": []}', errors: list[str] | None = None,
                 reply: Any = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.text = text
        self.errors = list(errors or [])
        self.reply = reply

    def converse(self, **request: Any) -> dict[str, Any]:
        self.calls.append(request)
        if self.errors:
            raise ClientError(self.errors.pop(0), "input echoed: " + SECRET_PROMPT)
        text = self.reply(request) if callable(self.reply) else self.text
        return {
            "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 40, "outputTokens": 10, "totalTokens": 50},
        }


class FakeS3:
    def __init__(self) -> None:
        self.objects: dict[str, str] = {}

    def put_object(self, **kwargs: Any) -> None:
        self.objects[kwargs["Key"]] = kwargs["Body"].decode()


def request(model: str = "us.amazon.nova-lite-v1:0", prompt: str = SECRET_PROMPT,
            max_tokens: int = 1024) -> dict[str, Any]:
    return {
        "modelId": model,
        "messages": [{"role": "user", "content": [{"text": prompt}]}],
        "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0.0},
    }


# --- the Lambda harness -------------------------------------------------


def test_an_allowed_call_is_answered_like_bedrock_with_the_reply_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    handler = load_handler(monkeypatch)
    bedrock = FakeBedrock()
    handler._bedrock = bedrock
    answer = handler.handler({"action": "converse", "run_id": "r1", **request()})
    assert answer["output"]["message"]["content"][0]["text"].startswith("{")
    assert answer["usage"] == {"inputTokens": 40, "outputTokens": 10, "totalTokens": 50}
    assert answer["stopReason"] == "end_turn"
    # 1024 asked for, 700 allowed.
    assert bedrock.calls[0]["inferenceConfig"] == {"maxTokens": 700, "temperature": 0.0}
    log = capsys.readouterr().out
    assert '"input_tokens": 40' in log
    assert SECRET_PROMPT not in log
    assert "claims" not in log


@pytest.mark.parametrize(
    ("event", "code"),
    [
        (request(model="anthropic.some-expensive-model"), "AccessDeniedException"),
        (request(prompt="x" * 12001), "ValidationException"),
        (request(max_tokens=0), "ValidationException"),
        ({**request(), "messages": [{"role": "user", "content": [{"image": {}}]}]}, "ValidationException"),
        ({**request(), "messages": []}, "ValidationException"),
        ({"action": "delete_everything"}, "ValidationException"),
    ],
)
def test_requests_outside_the_caps_never_reach_bedrock(
    monkeypatch: pytest.MonkeyPatch, event: dict[str, Any], code: str
) -> None:
    handler = load_handler(monkeypatch)
    bedrock = FakeBedrock()
    handler._bedrock = bedrock
    answer = handler.handler(event)
    assert answer["error"]["Code"] == code
    assert bedrock.calls == []


def test_a_bedrock_error_passes_its_code_but_never_its_message(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    handler = load_handler(monkeypatch)
    handler._bedrock = FakeBedrock(errors=["ThrottlingException"])
    answer = handler.handler(request())
    assert answer["error"]["Code"] == "ThrottlingException"
    assert SECRET_PROMPT not in json.dumps(answer)
    assert SECRET_PROMPT not in capsys.readouterr().out


def test_the_bucket_keeps_counts_and_scores_only(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = load_handler(monkeypatch, RESULTS_BUCKET="lab-results")
    handler._bedrock = FakeBedrock()
    s3 = FakeS3()
    handler._s3 = s3
    handler.handler({"run_id": "run-1", **request()})
    stored = handler.handler(
        {"action": "record_scores", "run_id": "run-1",
         "scores": {"chaos_correct": 12, "passes_all_gates": False, "model": "nova-lite"}}
    )
    assert stored == {"stored": "runs/run-1/scores.json"}
    keys = sorted(s3.objects)
    assert keys[0].startswith("runs/run-1/calls/") and keys[-1] == "runs/run-1/scores.json"
    everything = "".join(s3.objects.values())
    assert SECRET_PROMPT not in everything
    assert "claims" not in everything
    call = json.loads(s3.objects[keys[0]])
    assert set(call) == {"at", "model_id", "input_tokens", "output_tokens", "stop_reason",
                         "latency_ms", "max_tokens"}


@pytest.mark.parametrize(
    "scores",
    [
        {"note": SECRET_PROMPT},
        {"nested": {"a": 1}},
        {"bad key!": 1},
        {},
    ],
)
def test_scores_that_could_carry_text_are_refused(
    monkeypatch: pytest.MonkeyPatch, scores: dict[str, Any]
) -> None:
    handler = load_handler(monkeypatch, RESULTS_BUCKET="lab-results")
    s3 = FakeS3()
    handler._s3 = s3
    answer = handler.handler({"action": "record_scores", "scores": scores})
    assert answer["error"]["Code"] == "ValidationException"
    assert s3.objects == {}


def test_with_the_bucket_off_nothing_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = load_handler(monkeypatch)
    handler._bedrock = FakeBedrock()
    handler._s3 = None  # any use of S3 would fail
    assert "output" in handler.handler(request())
    answer = handler.handler({"action": "record_scores", "scores": {"a": 1}})
    assert answer["error"]["Code"] == "ValidationException"


# --- the laptop side ------------------------------------------------------


class FakeLambda:
    """Invokes the real handler in-process, through a JSON round trip."""

    def __init__(self, handler: types.ModuleType, function_error: str | None = None) -> None:
        self.handler = handler
        self.function_error = function_error
        self.invocations = 0

    def invoke(self, **kwargs: Any) -> dict[str, Any]:
        self.invocations += 1
        assert kwargs["InvocationType"] == "RequestResponse"
        if self.function_error:
            return {"FunctionError": self.function_error,
                    "Payload": io.BytesIO(json.dumps({"stackTrace": [SECRET_PROMPT]}).encode())}
        answer = self.handler.handler(json.loads(kwargs["Payload"]))
        return {"StatusCode": 200, "Payload": io.BytesIO(json.dumps(answer).encode())}


def _cited_reply(request: dict[str, Any]) -> str:
    return '{"claims": [], "hypotheses": []}'


def test_a_full_scoring_run_through_the_harness(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    handler = load_handler(monkeypatch, RESULTS_BUCKET="lab-results")
    bedrock = FakeBedrock(errors=["ThrottlingException"], reply=_cited_reply)
    handler._bedrock = bedrock
    handler._s3 = FakeS3()
    runtime = LambdaConverseRuntime("bedrock-test-lab", "us-west-2", run_id="run-2",
                                    lambda_client=FakeLambda(handler))
    run = score_bedrock_model(
        "us.amazon.nova-lite-v1:0", "us-west-2", load_baseline(REPO / DEFAULT_BASELINE_PATH),
        partial_path=tmp_path / "run.jsonl", runtime_client=runtime, max_tokens=700,
        sleep=lambda _s: None,
    )
    assert run.scores.chaos_total == 18
    assert run.usage.retries == 1  # the throttle was retried through the harness
    assert run.usage.calls == len(bedrock.calls) - 1
    # Every real prompt fits well inside the lab's 12,000-character cap.
    longest = max(len(c["messages"][0]["content"][0]["text"]) for c in bedrock.calls)
    assert longest < 12000 // 2
    key = runtime.record_scores(run.scores, calls=run.usage.calls,
                                input_tokens=run.usage.input_tokens,
                                output_tokens=run.usage.output_tokens)
    assert key == "runs/run-2/scores.json"


def test_a_harness_refusal_is_raised_like_a_bedrock_error(monkeypatch: pytest.MonkeyPatch) -> None:
    handler = load_handler(monkeypatch)
    handler._bedrock = FakeBedrock()
    runtime = LambdaConverseRuntime("f", "us-west-2", lambda_client=FakeLambda(handler))
    with pytest.raises(HarnessError) as caught:
        runtime.converse(**request(model="not.allowed"))
    assert caught.value.response["Error"]["Code"] == "AccessDeniedException"


def test_a_crashed_function_never_passes_on_its_trace() -> None:
    runtime = LambdaConverseRuntime("f", "us-west-2",
                                    lambda_client=FakeLambda(types.ModuleType("x"), "Unhandled"))
    with pytest.raises(BedrockError) as caught:
        runtime.converse(**request())
    assert SECRET_PROMPT not in str(caught.value)


def test_run_ids_are_safe_and_short() -> None:
    run_id = default_run_id("us.amazon.nova-lite-v1:0 / weird")
    assert re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", run_id)


def test_cli_lambda_flag_scores_through_the_harness(capsys: pytest.CaptureFixture[str]) -> None:
    seen: dict[str, Any] = {}
    recorded: list[str] = []

    class FakeRuntime:
        def __init__(self, function_name: str, region: str, *, run_id: str) -> None:
            seen.update(function_name=function_name, region=region, run_id=run_id)

        def record_scores(self, scores: BackendScores, **counts: int) -> str:
            recorded.append(scores.backend_name)
            return "runs/x/scores.json"

    def fake_score(model_id: str, region: str, baseline: Any, **kwargs: Any) -> BedrockScoreRun:
        seen.update(kwargs)
        return BedrockScoreRun(model_id=model_id, region=region,
                               scores=BackendScores(backend_name=f"bedrock:{model_id}"),
                               usage=BedrockUsage(), partial_path="p.jsonl")

    code = cli.main(
        ["check", "bedrock", "--model-id", "us.amazon.nova-lite-v1:0", "--region", "us-west-2",
         "--lambda", "bedrock-test-lab"],
        score_bedrock=fake_score, bedrock_lambda_runtime=FakeRuntime,
    )
    out = capsys.readouterr().out
    assert code == 1
    assert seen["function_name"] == "bedrock-test-lab"
    assert isinstance(seen["runtime_client"], FakeRuntime)
    assert seen["max_tokens"] == cli.LAB_MAX_OUTPUT_TOKENS == 700
    assert recorded == ["bedrock:us.amazon.nova-lite-v1:0"]
    assert "through the scoring lab's function bedrock-test-lab" in out
    assert "runs/x/scores.json" in out


def test_cli_lambda_flag_needs_a_name(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["check", "bedrock", "--model-id", "m", "--region", "r", "--lambda", " "],
                    score_bedrock=lambda *a, **k: pytest.fail("must not score"))
    assert code == 1
    assert "function name" in capsys.readouterr().err


# --- the Terraform's guard rails -----------------------------------------


def _tf() -> str:
    return "\n".join(p.read_text() for p in sorted(TF.glob("*.tf")))


def test_nothing_runs_or_listens_when_idle() -> None:
    tf = _tf()
    for absent in ("aws_vpc", "aws_nat_gateway", "aws_instance", "aws_lambda_function_url",
                   "aws_apigatewayv2", "aws_api_gateway", "aws_lambda_permission",
                   "aws_dynamodb", "aws_opensearch", "provisioned"):
        assert absent not in tf, absent


def test_the_function_matches_the_design() -> None:
    tf = _tf()
    assert 'runtime          = "python3.13"' in tf
    assert "memory_size      = 256" in tf
    assert "timeout          = 60" in tf
    assert "maximum_retry_attempts = 0" in tf
    variables = (TF / "variables.tf").read_text()
    for name, default in (("reserved_concurrency", "2"), ("max_prompt_chars", "12000"),
                          ("max_output_tokens", "700"), ("log_retention_days", "14"),
                          ("results_expiry_days", "90"), ("bedrock_budget_usd", "10"),
                          ("enable_results_bucket", "false"), ("enable_kill_switch", "true")):
        block = variables.split(f'variable "{name}"', 1)[1].split("\nvariable ", 1)[0]
        assert re.search(rf"default\s+=\s+{default}\b", block), name
    assert '"us.amazon.nova-lite-v1:0", "us.amazon.nova-2-lite-v1:0"' in variables


def test_the_harness_role_is_least_privilege() -> None:
    main = (TF / "main.tf").read_text()
    policy = main.split('data "aws_iam_policy_document" "harness"', 1)[1].split(
        'resource "aws_iam_role_policy" "harness"', 1)[0]
    actions = set(re.findall(r'"((?:bedrock|logs|s3):[A-Za-z*]+)"', policy))
    actions.discard("bedrock:InferenceProfileArn")  # a condition key, not an action
    assert actions == {"bedrock:InvokeModel", "logs:CreateLogStream", "logs:PutLogEvents",
                       "s3:PutObject"}
    assert "bedrock:InferenceProfileArn" in policy
    assert '"*"' not in policy


def test_results_bucket_is_private_encrypted_and_expiring() -> None:
    main = (TF / "main.tf").read_text()
    for needle in ("block_public_acls       = true", "restrict_public_buckets = true",
                   'sse_algorithm = "AES256"', "days = var.results_expiry_days",
                   "aws:SecureTransport", "BucketOwnerEnforced"):
        assert needle in main, needle


def test_the_bedrock_budget_has_alerts_and_a_kill_switch() -> None:
    main = (TF / "main.tf").read_text()
    assert 'values = ["Amazon Bedrock"]' in main
    assert "for_each = [50, 80, 100]" in main
    action = main.split('resource "aws_budgets_budget_action" "kill_switch"', 1)[1]
    assert 'action_type        = "APPLY_IAM_POLICY"' in action
    assert 'approval_model     = "AUTOMATIC"' in action
    assert "action_threshold_value = 100" in action
    assert "roles      = [aws_iam_role.harness.name]" in action
    # Budgets may attach only the deny policy, only to the harness role.
    assert '"iam:AttachRolePolicy", "iam:DetachRolePolicy"' in main
    assert "iam:PolicyARN" in main


def test_the_ec2_lab_is_a_separate_lab() -> None:
    assert not (REPO / "lab" / "aws" / "terraform" / "lambda.tf").exists()
    assert "aws-serverless" not in (REPO / "lab" / "aws" / "terraform" / "main.tf").read_text()
