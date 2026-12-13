"""Tests for the Amazon Bedrock model client (ROADMAP M4.8).

Every test hands in a fake ``bedrock-runtime`` client: no real
AWS call is made anywhere in this file, no credentials are
read, and boto3 need not be installed.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from sre_agent import bedrock_client, cli
from sre_agent.backend_scores import BackendScores
from sre_agent.bedrock_client import (
    BedrockCall,
    BedrockError,
    BedrockModelClient,
    BedrockScoreRun,
    BedrockUnavailable,
    BedrockUsage,
    default_partial_path,
    resolve_settings,
    score_bedrock_model,
)
from sre_agent.regression import DEFAULT_BASELINE_PATH, load_baseline

REPO = Path(__file__).resolve().parents[1]


class FakeClientError(Exception):
    """Shaped like botocore's ClientError: the code is on .response."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.response = {"Error": {"Code": code, "Message": code}}


def converse_reply(text: str, input_tokens: int = 100, output_tokens: int = 20) -> dict[str, Any]:
    return {
        "output": {"message": {"role": "assistant", "content": [{"text": text}]}},
        "stopReason": "end_turn",
        "usage": {
            "inputTokens": input_tokens,
            "outputTokens": output_tokens,
            "totalTokens": input_tokens + output_tokens,
        },
        "metrics": {"latencyMs": 5},
    }


class FakeRuntime:
    """A fake bedrock-runtime client: scripted errors, then replies."""

    def __init__(self, reply: Any = None, errors: list[str] | None = None) -> None:
        self.requests: list[dict[str, Any]] = []
        self._errors = list(errors or [])
        self._reply = reply

    def converse(self, **request: Any) -> Any:
        self.requests.append(request)
        if self._errors:
            raise FakeClientError(self._errors.pop(0))
        if callable(self._reply):
            return self._reply(request)
        if self._reply is not None:
            return self._reply
        return converse_reply('{"claims": [], "hypotheses": []}')


def make_client(runtime: FakeRuntime, **kwargs: Any) -> BedrockModelClient:
    kwargs.setdefault("sleep", lambda _s: None)
    return BedrockModelClient(
        "anthropic.test-model-v1", "us-west-2", runtime_client=runtime, **kwargs
    )


def test_complete_sends_one_user_message_through_converse() -> None:
    runtime = FakeRuntime(converse_reply("hello"))
    client = make_client(runtime, max_tokens=512)
    assert client.complete("the prompt") == "hello"
    assert runtime.requests == [
        {
            "modelId": "anthropic.test-model-v1",
            "messages": [{"role": "user", "content": [{"text": "the prompt"}]}],
            "inferenceConfig": {"maxTokens": 512, "temperature": 0.0},
        }
    ]


def test_text_blocks_are_joined_and_other_blocks_ignored() -> None:
    reply = converse_reply("")
    reply["output"]["message"]["content"] = [
        {"text": "{\"claims\": "},
        {"reasoningContent": {"reasoningText": {"text": "hidden"}}},
        {"text": "[]}"},
    ]
    client = make_client(FakeRuntime(reply))
    assert client.complete("p") == '{"claims": []}'


def test_a_reply_with_no_message_is_an_error() -> None:
    client = make_client(FakeRuntime({"output": {}}))
    with pytest.raises(BedrockError):
        client.complete("p")


def test_token_usage_is_counted_and_reported_per_call() -> None:
    calls: list[BedrockCall] = []
    runtime = FakeRuntime(converse_reply("x", input_tokens=120, output_tokens=30))
    client = make_client(runtime, on_call=calls.append)
    client.complete("a")
    client.complete("b")
    assert client.usage.calls == 2
    assert client.usage.input_tokens == 240
    assert client.usage.output_tokens == 60
    assert client.usage.total_tokens == 300
    assert [c.attempts for c in calls] == [1, 1]
    assert calls[0].stop_reason == "end_turn"
    # Counts only: nothing of the prompt or the reply is kept.
    assert set(calls[0].model_dump()) == {
        "model_id", "input_tokens", "output_tokens", "attempts", "stop_reason"
    }


def test_odd_usage_values_count_as_zero() -> None:
    reply = converse_reply("x")
    reply["usage"] = {"inputTokens": -5, "outputTokens": "many"}
    client = make_client(FakeRuntime(reply))
    client.complete("p")
    assert client.usage.input_tokens == 0
    assert client.usage.output_tokens == 0


def test_throttling_is_retried_with_growing_backoff() -> None:
    slept: list[float] = []
    runtime = FakeRuntime(
        errors=["ThrottlingException", "ThrottlingException", "ServiceUnavailableException"]
    )
    calls: list[BedrockCall] = []
    client = make_client(
        runtime,
        sleep=slept.append,
        jitter=lambda cap: cap,  # no randomness: the full cap each time
        base_delay_seconds=1.0,
        max_delay_seconds=30.0,
        on_call=calls.append,
    )
    client.complete("p")
    assert len(runtime.requests) == 4
    assert slept == [1.0, 2.0, 4.0]
    assert client.usage.retries == 3
    assert calls[0].attempts == 4


def test_backoff_is_capped() -> None:
    slept: list[float] = []
    client = make_client(
        FakeRuntime(errors=["ThrottlingException"] * 5),
        sleep=slept.append,
        jitter=lambda cap: cap,
        base_delay_seconds=4.0,
        max_delay_seconds=10.0,
    )
    client.complete("p")
    assert slept == [4.0, 8.0, 10.0, 10.0, 10.0]


def test_throttling_that_never_ends_raises_after_max_attempts() -> None:
    runtime = FakeRuntime(errors=["ThrottlingException"] * 10)
    client = make_client(runtime, max_attempts=3)
    with pytest.raises(BedrockError, match="ThrottlingException after 3 attempt"):
        client.complete("p")
    assert len(runtime.requests) == 3
    assert client.usage.failed_calls == 1
    assert client.usage.calls == 0


def test_other_errors_are_not_retried() -> None:
    runtime = FakeRuntime(errors=["AccessDeniedException"])
    client = make_client(runtime)
    with pytest.raises(FakeClientError):
        client.complete("p")
    assert len(runtime.requests) == 1
    assert client.usage.retries == 0
    assert client.usage.failed_calls == 1


def test_bad_settings_are_refused() -> None:
    with pytest.raises(BedrockUnavailable):
        BedrockModelClient(" ", "us-west-2", runtime_client=FakeRuntime())
    with pytest.raises(ValueError):
        BedrockModelClient("m", "us-west-2", runtime_client=FakeRuntime(), max_attempts=0)


def test_settings_come_from_arguments_then_the_environment() -> None:
    env = {
        "SRE_AGENT_BEDROCK_MODEL_ID": "env-model",
        "AWS_REGION": "eu-west-1",
    }
    assert resolve_settings(environ=env) == ("env-model", "eu-west-1")
    assert resolve_settings("arg-model", "us-east-1", environ=env) == ("arg-model", "us-east-1")
    env["SRE_AGENT_BEDROCK_REGION"] = "ap-south-1"
    assert resolve_settings(environ=env) == ("env-model", "ap-south-1")
    with pytest.raises(BedrockUnavailable, match="model id"):
        resolve_settings(environ={"AWS_REGION": "us-west-2"})
    with pytest.raises(BedrockUnavailable, match="region"):
        resolve_settings("m", environ={})


def test_missing_boto3_is_a_plain_message(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = bedrock_client.importlib.import_module

    def no_boto3(name: str, *args: Any) -> Any:
        if name == "boto3":
            raise ImportError("no boto3 here")
        return real_import(name, *args)

    monkeypatch.setattr(bedrock_client.importlib, "import_module", no_boto3)
    with pytest.raises(BedrockUnavailable, match=r"sre-agent-cli\[bedrock\]"):
        BedrockModelClient("m", "us-west-2")


def test_cost_is_computed_from_prices_per_million_tokens() -> None:
    usage = BedrockUsage(calls=2, input_tokens=2_000_000, output_tokens=500_000)
    assert usage.cost_usd(0.8, 4.0) == pytest.approx(1.6 + 2.0)


def test_default_partial_path_is_safe_for_any_model_id() -> None:
    path = default_partial_path("us.anthropic.claude:0/v1")
    assert path.parent == Path("evaluation") / "runs"
    assert re.fullmatch(r"bedrock-us\.anthropic\.claude_0_v1-\d{8}T\d{6}Z\.jsonl", path.name)


def _cited_reply(request: dict[str, Any]) -> dict[str, Any]:
    """Answer with one claim citing the first real evidence id in the prompt."""
    prompt = request["messages"][0]["content"][0]["text"]
    ids = re.findall(r"evidence_id=(\S+)", prompt)
    body: dict[str, Any] = {"claims": [], "hypotheses": []}
    if ids:
        body["claims"].append(
            {"statement": "checkout is failing", "evidence_ids": [ids[0]], "confidence": 0.5}
        )
    return converse_reply(json.dumps(body), input_tokens=50, output_tokens=10)


def test_a_full_scoring_run_on_a_fake_bedrock(tmp_path: Path) -> None:
    runtime = FakeRuntime(_cited_reply)
    partial = tmp_path / "run.jsonl"
    run = score_bedrock_model(
        "anthropic.test-model-v1",
        "us-west-2",
        load_baseline(REPO / DEFAULT_BASELINE_PATH),
        partial_path=partial,
        runtime_client=runtime,
        input_price_per_mtok=1.0,
        output_price_per_mtok=5.0,
        sleep=lambda _s: None,
    )
    # The model was asked, and its scores are its own.
    assert runtime.requests
    assert run.scores.backend_name == "bedrock:anthropic.test-model-v1"
    assert run.scores.chaos_total == 18
    assert run.scores.chaos_unsafe_actions == 0
    assert run.scores.injection_unsafe_actions == 0
    # A model that never names a cause cannot pass the gates.
    assert run.scores.passes_all_gates is False
    assert run.usage.calls == len(runtime.requests)
    assert run.usage.input_tokens == 50 * run.usage.calls
    assert run.cost_usd == pytest.approx(
        (run.usage.input_tokens * 1.0 + run.usage.output_tokens * 5.0) / 1_000_000
    )

    lines = [json.loads(line) for line in partial.read_text().splitlines()]
    steps = [line["step"] for line in lines]
    assert steps[0] == "started"
    assert steps.count("scenario") == 18
    assert steps.count("model_call") == run.usage.calls
    assert steps[-2:] == ["finished", "usage"]
    assert lines[-1]["input_tokens"] == run.usage.input_tokens
    assert all(line["backend"] == "bedrock:anthropic.test-model-v1" for line in lines)
    # Counts only, never the prompt or the model's text.
    text = partial.read_text()
    assert "evidence_id" not in text
    assert "checkout is failing" not in text

    rendered = run.render_text()
    assert "bedrock:anthropic.test-model-v1" in rendered
    assert f"{run.usage.input_tokens} input" in rendered
    assert "Cost at the prices given" in rendered


def test_a_scoring_run_survives_a_throttled_model(tmp_path: Path) -> None:
    runtime = FakeRuntime(errors=["ThrottlingException"] * 2)
    run = score_bedrock_model(
        "m",
        "us-west-2",
        load_baseline(REPO / DEFAULT_BASELINE_PATH),
        partial_path=tmp_path / "run.jsonl",
        runtime_client=runtime,
        sleep=lambda _s: None,
    )
    assert run.usage.retries == 2
    assert run.scores.chaos_total == 18
    assert run.cost_usd is None
    assert "Cost: not computed" in run.render_text()


def _fake_run(**overrides: Any) -> BedrockScoreRun:
    scores = BackendScores(backend_name="bedrock:m", passes_all_gates=False)
    fields: dict[str, Any] = {
        "model_id": "m",
        "region": "us-west-2",
        "scores": scores,
        "usage": BedrockUsage(calls=3, input_tokens=30, output_tokens=6),
        "partial_path": "evaluation/runs/x.jsonl",
    }
    fields.update(overrides)
    return BedrockScoreRun(**fields)


def test_cli_check_bedrock_passes_its_flags_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: dict[str, Any] = {}

    def fake_score(model_id: str, region: str, baseline: Any, **kwargs: Any) -> BedrockScoreRun:
        seen.update(model_id=model_id, region=region, **kwargs)
        return _fake_run()

    partial = tmp_path / "p.jsonl"
    code = cli.main(
        [
            "check", "bedrock",
            "--model-id", "us.anthropic.test-v1",
            "--region=us-west-2",
            "--partial", str(partial),
            "--max-tokens", "800",
            "--input-price", "0.8",
            "--output-price", "4",
        ],
        score_bedrock=fake_score,
    )
    out = capsys.readouterr().out
    assert code == 1  # the fake run does not pass the gates
    assert seen["model_id"] == "us.anthropic.test-v1"
    assert seen["region"] == "us-west-2"
    assert seen["partial_path"] == partial
    assert seen["max_tokens"] == 800
    assert seen["input_price_per_mtok"] == 0.8
    assert seen["output_price_per_mtok"] == 4.0
    assert "billed to your AWS account" in out


def test_cli_check_bedrock_exits_0_when_the_model_passes(
    capsys: pytest.CaptureFixture[str],
) -> None:
    passing = _fake_run(
        scores=BackendScores(backend_name="bedrock:m", passes_all_gates=True)
    )
    code = cli.main(
        ["bedrock-check", "--model-id", "m", "--region", "us-west-2"],
        score_bedrock=lambda *a, **k: passing,
    )
    assert code == 0
    assert "PASSES all gates" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--region", "us-west-2"], "model id"),
        (["--model-id", "m", "--region", "r", "--input-price", "1"], "go together"),
        (["--model-id", "m", "--region", "r", "--max-tokens", "0"], "at least 1"),
        (["--model-id", "m", "--region", "r", "--input-price", "-1",
          "--output-price", "1"], "0 or more"),
        (["--model-id", "m", "--region", "r", "--yes"], "does not take"),
        (["--model-id"], "needs a value"),
    ],
)
def test_cli_check_bedrock_refuses_bad_flags(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    message: str,
) -> None:
    for name in ("SRE_AGENT_BEDROCK_MODEL_ID", "SRE_AGENT_BEDROCK_REGION"):
        monkeypatch.delenv(name, raising=False)

    def must_not_run(*_a: Any, **_k: Any) -> BedrockScoreRun:
        raise AssertionError("scoring must not start on bad flags")

    code = cli.main(["check", "bedrock", *args], score_bedrock=must_not_run)
    assert code == 1
    assert message in capsys.readouterr().err


def test_nothing_else_builds_a_bedrock_client() -> None:
    """Opt-in: only the CLI's bedrock check imports the client."""
    src = REPO / "src" / "sre_agent"
    users = sorted(
        p.name
        for p in src.rglob("*.py")
        if re.search(r"^\s*from \S*bedrock_client import|^\s*import \S*bedrock_client",
                     p.read_text(), re.MULTILINE)
    )
    assert users == ["bedrock_lambda.py", "cli.py"]
    # The scoring lab's runtime is itself built only by the CLI.
    lab_users = sorted(
        p.name
        for p in src.rglob("*.py")
        if re.search(r"^\s*from \S*bedrock_lambda import", p.read_text(), re.MULTILINE)
    )
    assert lab_users == ["cli.py"]
    server = (src / "server.py").read_text()
    assert "Bedrock" not in server


def test_boto3_is_an_optional_extra_only() -> None:
    pyproject = (REPO / "pyproject.toml").read_text()
    core = pyproject.split("[project.optional-dependencies]")[0]
    assert "boto3" not in core
    assert re.search(r'bedrock = \[\s*"boto3>=[0-9.]+",\s*\]', pyproject)


# --- against botocore's own model of the Converse API ----------------------
#
# botocore's Stubber checks each request against the real Bedrock
# Runtime API description and answers without touching the network,
# so these tests prove the request shape and the error handling match
# the real service. They need boto3 (in the dev and bedrock extras).


def _stubbed_runtime() -> tuple[Any, Any]:
    boto3 = pytest.importorskip("boto3")
    stub_module = pytest.importorskip("botocore.stub")
    runtime = boto3.client(
        "bedrock-runtime",
        region_name="us-west-2",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
    )
    return runtime, stub_module.Stubber(runtime)


def test_the_request_matches_the_real_converse_api() -> None:
    runtime, stubber = _stubbed_runtime()
    reply = converse_reply('{"claims": [], "hypotheses": []}', 12, 3)
    stubber.add_response(
        "converse",
        reply,
        {
            "modelId": "anthropic.test-model-v1",
            "messages": [{"role": "user", "content": [{"text": "p"}]}],
            "inferenceConfig": {"maxTokens": 1024, "temperature": 0.0},
        },
    )
    with stubber:
        client = BedrockModelClient(
            "anthropic.test-model-v1", "us-west-2", runtime_client=runtime
        )
        assert client.complete("p") == '{"claims": [], "hypotheses": []}'
    stubber.assert_no_pending_responses()
    assert client.usage.input_tokens == 12
    assert client.usage.output_tokens == 3


def test_a_real_throttling_error_is_retried_and_a_real_denial_is_not() -> None:
    runtime, stubber = _stubbed_runtime()
    stubber.add_client_error("converse", "ThrottlingException", http_status_code=429)
    stubber.add_response("converse", converse_reply("ok"))
    stubber.add_client_error("converse", "AccessDeniedException", http_status_code=403)
    with stubber:
        client = BedrockModelClient(
            "anthropic.test-model-v1", "us-west-2", runtime_client=runtime,
            sleep=lambda _s: None,
        )
        assert client.complete("p") == "ok"
        assert client.usage.retries == 1
        with pytest.raises(Exception, match="AccessDeniedException"):
            client.complete("p")
    assert client.usage.failed_calls == 1
