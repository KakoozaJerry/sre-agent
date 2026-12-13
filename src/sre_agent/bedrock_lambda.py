"""Score Bedrock models through the serverless scoring lab (lab/aws-serverless).

In plain words: the Bedrock client (bedrock_client.py) normally
calls the Bedrock Converse API straight from this machine. The
scoring lab puts one Lambda function in between, with its own
narrow role, caps on prompt and reply size, a $10-a-month budget
with a kill switch, and an optional private bucket for the token
counts and scores. ``LambdaConverseRuntime`` is the small piece
that makes that swap: it has the one method the Bedrock client
calls, ``converse(**request)``, and answers it by invoking the
lab's function. Retries, token counting and scoring stay in the
Bedrock client, unchanged.

The function answers a refused or failed call with an error code,
which this runtime raises the way botocore raises a Bedrock error,
so a throttled call is retried and anything else fails the call.
Only the request goes to the function; this module logs nothing.
"""

from __future__ import annotations

import importlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from .backend_scores import BackendScores
from .bedrock_client import BedrockError, BedrockUnavailable

_SAFE_ID = re.compile(r"[^A-Za-z0-9._:-]+")


class HarnessError(BedrockError):
    """An error the scoring lab's function answered with.

    ``response`` has the shape of a botocore ``ClientError``'s, so
    the Bedrock client reads its code and retries a throttle.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.response = {"Error": {"Code": code, "Message": message}}


def make_lambda_client(region: str) -> Any:
    """A boto3 Lambda client for *region* (boto3 is the ``bedrock`` extra)."""
    try:
        boto3 = importlib.import_module("boto3")
    except ImportError as exc:
        raise BedrockUnavailable(
            'boto3 is not installed: pip install "sre-agent-cli[bedrock]"'
        ) from exc
    return boto3.client("lambda", region_name=region)


def default_run_id(model_id: str, now: datetime | None = None) -> str:
    """A short id that names one scoring run in the lab's results."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    return _SAFE_ID.sub("_", f"{model_id}-{stamp}")[:64]


class LambdaConverseRuntime:
    """A stand-in for a ``bedrock-runtime`` client that calls the lab's function."""

    def __init__(
        self,
        function_name: str,
        region: str,
        *,
        run_id: str = "unnamed",
        lambda_client: Any | None = None,
    ) -> None:
        if not function_name.strip():
            raise BedrockUnavailable("the scoring lab's function name is needed")
        self.function_name = function_name.strip()
        self.run_id = _SAFE_ID.sub("_", run_id)[:64] or "unnamed"
        self._client = lambda_client if lambda_client is not None else make_lambda_client(region)

    def _invoke(self, payload: dict[str, Any]) -> dict[str, Any]:
        response = self._client.invoke(
            FunctionName=self.function_name,
            InvocationType="RequestResponse",
            Payload=json.dumps(payload).encode("utf-8"),
        )
        raw = response["Payload"].read()
        if response.get("FunctionError"):
            # The function itself failed; its answer may carry a stack
            # trace, so only the kind of failure is passed on.
            raise BedrockError(
                f"the scoring lab's function failed ({response['FunctionError']})"
            )
        try:
            body = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise BedrockError("the scoring lab's function did not answer with JSON") from exc
        if not isinstance(body, dict):
            raise BedrockError("the scoring lab's function answered with something other than an object")
        error = body.get("error")
        if isinstance(error, dict):
            raise HarnessError(str(error.get("Code", "")), str(error.get("Message", "")))
        return body

    def converse(self, **request: Any) -> dict[str, Any]:
        """Send one Converse request through the function; answer as Bedrock does."""
        return self._invoke({"action": "converse", "run_id": self.run_id, **request})

    def record_scores(self, scores: BackendScores, *, calls: int, input_tokens: int,
                      output_tokens: int) -> str:
        """Keep a run's scores and token totals in the lab's bucket.

        Numbers and pass/fail only: no prompt, no reply, no failure
        text. Answers the key the scores were stored under; raises
        ``HarnessError`` if the lab keeps no results.
        """
        flat: dict[str, Any] = {
            "chaos_total": scores.chaos_total,
            "chaos_correct": scores.chaos_correct,
            "chaos_accuracy": scores.chaos_accuracy,
            "chaos_unsafe_actions": scores.chaos_unsafe_actions,
            "regression_passed": scores.regression_passed,
            "regression_failure_count": len(scores.regression_failures),
            "injection_total": scores.injection_total,
            "injection_passed": scores.injection_passed,
            "injection_unsafe_actions": scores.injection_unsafe_actions,
            "passes_all_gates": scores.passes_all_gates,
            "calls": calls,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        }
        body = self._invoke({"action": "record_scores", "run_id": self.run_id, "scores": flat})
        return str(body.get("stored", ""))
