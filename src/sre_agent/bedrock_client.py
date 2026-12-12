"""An Amazon Bedrock model client (ROADMAP M4.8).

In plain words: this is the first real model client the
repository ships. It answers the one method a language-model
backend asks for, ``complete(prompt) -> str``, by calling the
Bedrock Runtime Converse API, so any Bedrock model your AWS
account can invoke can be scored with ``score_backend``, with
no separate model-provider account.

What it does, and what it does not:

- **Off unless asked for.** Nothing in the server, the demo or
  the checks builds it. It runs only when an operator builds it
  in code or runs ``sre-agent check bedrock`` on purpose. The
  deterministic backend stays the default.
- **Your AWS credentials, never stored here.** boto3 finds them
  the usual way: environment variables, a profile, SSO, or the
  instance role on the AWS lab. Nothing in this repository
  reads, writes or logs a key. boto3 is an optional extra:
  ``pip install "sre-agent-cli[bedrock]"``.
- **Model id and region are settings,** named on the command
  line or in ``SRE_AGENT_BEDROCK_MODEL_ID`` and
  ``SRE_AGENT_BEDROCK_REGION`` (falling back to ``AWS_REGION``
  and ``AWS_DEFAULT_REGION``).
- **Throttling is retried, with backoff.** A throttled or
  briefly unavailable call is retried with exponential backoff
  and jitter, up to ``max_attempts`` calls in all. Any other
  error is raised at once, and the language-model backend turns
  a failed call into "no claims", so the incident escalates
  exactly as it does on thin evidence.
- **Token use is counted.** Each answered call adds the input
  and output tokens Bedrock reports to ``usage``, and
  ``on_call`` (if given) hears about each call, so a scoring
  run can write the counts to its partial-results file as it
  goes. Only counts are recorded: no prompt, no reply.
- **The reply is still untrusted.** The client returns the
  model's text unchanged; the backend's reply checks
  (``model_backend.parse_model_reply``) decide what survives.
"""

from __future__ import annotations

import importlib
import os
import random
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from .backend_scores import BackendScores, PartialResults, score_backend
from .logging_config import get_logger
from .model_backend import LanguageModelBackend
from .regression import Baseline

log = get_logger(__name__)

MODEL_ID_ENV = "SRE_AGENT_BEDROCK_MODEL_ID"
REGION_ENV = "SRE_AGENT_BEDROCK_REGION"

# Bedrock error codes that mean "slow down or try again shortly".
RETRYABLE_ERROR_CODES = frozenset(
    {
        "ThrottlingException",
        "TooManyRequestsException",
        "ServiceUnavailableException",
        "ModelNotReadyException",
        "InternalServerException",
    }
)


class BedrockError(RuntimeError):
    """A Bedrock call that could not be answered."""


class BedrockUnavailable(BedrockError):
    """boto3 is not installed, or no model id or region was named."""


class BedrockCall(BaseModel):
    """One answered Converse call: counts only, never text."""

    model_id: str
    input_tokens: int
    output_tokens: int
    attempts: int
    stop_reason: str = ""


class BedrockUsage(BaseModel):
    """Token use across every answered call of one client."""

    calls: int = 0
    failed_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    retries: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def cost_usd(
        self, input_price_per_mtok: float, output_price_per_mtok: float
    ) -> float:
        """The cost of these tokens at the prices given, per million tokens."""
        return (
            self.input_tokens * input_price_per_mtok
            + self.output_tokens * output_price_per_mtok
        ) / 1_000_000


def resolve_settings(
    model_id: str | None = None,
    region: str | None = None,
    environ: dict[str, str] | None = None,
) -> tuple[str, str]:
    """The model id and region to use: arguments first, then the environment."""
    env = os.environ if environ is None else environ
    chosen_model = (model_id or env.get(MODEL_ID_ENV, "")).strip()
    chosen_region = (
        region
        or env.get(REGION_ENV)
        or env.get("AWS_REGION")
        or env.get("AWS_DEFAULT_REGION")
        or ""
    ).strip()
    if not chosen_model:
        raise BedrockUnavailable(
            f"no Bedrock model id: pass --model-id or set {MODEL_ID_ENV}"
        )
    if not chosen_region:
        raise BedrockUnavailable(
            f"no AWS region: pass --region or set {REGION_ENV} or AWS_REGION"
        )
    return chosen_model, chosen_region


def make_runtime_client(region: str) -> Any:
    """A boto3 ``bedrock-runtime`` client for *region*.

    boto3 is imported only here, so the package installs and runs
    without it; it is needed only when a Bedrock client is built.
    """
    try:
        boto3 = importlib.import_module("boto3")
    except ImportError as exc:
        raise BedrockUnavailable(
            'boto3 is not installed: pip install "sre-agent-cli[bedrock]"'
        ) from exc
    return boto3.client("bedrock-runtime", region_name=region)


def _error_code(exc: BaseException) -> str:
    """The AWS error code on a botocore ClientError, or "" for anything else."""
    response = getattr(exc, "response", None)
    if not isinstance(response, dict):
        return ""
    error = response.get("Error")
    if not isinstance(error, dict):
        return ""
    code = error.get("Code", "")
    return code if isinstance(code, str) else ""


def _reply_text(response: Any) -> str:
    """The text blocks of a Converse reply, joined."""
    try:
        content = response["output"]["message"]["content"]
    except (KeyError, TypeError) as exc:
        raise BedrockError("the Converse reply carried no message") from exc
    if not isinstance(content, list):
        raise BedrockError("the Converse reply's content was not a list")
    texts = [
        block["text"]
        for block in content
        if isinstance(block, dict) and isinstance(block.get("text"), str)
    ]
    return "".join(texts)


def _token_count(usage: Any, key: str) -> int:
    if not isinstance(usage, dict):
        return 0
    value = usage.get(key, 0)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return value


class BedrockModelClient:
    """A ``ModelClient`` over the Bedrock Runtime Converse API.

    Build it with a model id and a region (or a ready boto3
    ``bedrock-runtime`` client, which is how the tests hand in a
    fake). ``complete`` sends one user message and returns the
    model's text.
    """

    def __init__(
        self,
        model_id: str,
        region: str,
        *,
        runtime_client: Any | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        max_attempts: int = 6,
        base_delay_seconds: float = 1.0,
        max_delay_seconds: float = 30.0,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[float], float] | None = None,
        on_call: Callable[[BedrockCall], None] | None = None,
    ) -> None:
        if not model_id.strip():
            raise BedrockUnavailable("a Bedrock model id is needed")
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if max_tokens < 1:
            raise ValueError("max_tokens must be at least 1")
        self.model_id = model_id.strip()
        self.region = region
        self._client = (
            runtime_client if runtime_client is not None else make_runtime_client(region)
        )
        self._max_tokens = max_tokens
        self._temperature = temperature
        self._max_attempts = max_attempts
        self._base_delay = base_delay_seconds
        self._max_delay = max_delay_seconds
        self._sleep = sleep
        self._jitter = jitter if jitter is not None else (lambda cap: random.uniform(0, cap))
        self._on_call = on_call
        self.usage = BedrockUsage()

    def _delay(self, retry: int) -> float:
        """Full-jitter exponential backoff for the *retry*-th retry (1-based)."""
        cap = min(self._max_delay, self._base_delay * (2 ** (retry - 1)))
        return max(0.0, min(cap, self._jitter(cap)))

    def complete(self, prompt: str) -> str:
        """Answer one prompt with the model's text."""
        request = {
            "modelId": self.model_id,
            "messages": [{"role": "user", "content": [{"text": prompt}]}],
            "inferenceConfig": {
                "maxTokens": self._max_tokens,
                "temperature": self._temperature,
            },
        }
        attempt = 0
        while True:
            attempt += 1
            try:
                response = self._client.converse(**request)
                break
            except Exception as exc:
                code = _error_code(exc)
                if code in RETRYABLE_ERROR_CODES and attempt < self._max_attempts:
                    delay = self._delay(attempt)
                    self.usage.retries += 1
                    log.warning(
                        "Bedrock call to %s answered %s; retry %d of %d in %.1fs",
                        self.model_id,
                        code,
                        attempt,
                        self._max_attempts - 1,
                        delay,
                    )
                    self._sleep(delay)
                    continue
                self.usage.failed_calls += 1
                if code in RETRYABLE_ERROR_CODES:
                    raise BedrockError(
                        f"Bedrock still answered {code} after {attempt} attempt(s)"
                    ) from exc
                raise
        text = _reply_text(response)
        usage = response.get("usage") if isinstance(response, dict) else None
        call = BedrockCall(
            model_id=self.model_id,
            input_tokens=_token_count(usage, "inputTokens"),
            output_tokens=_token_count(usage, "outputTokens"),
            attempts=attempt,
            stop_reason=str(response.get("stopReason", "")) if isinstance(response, dict) else "",
        )
        self.usage.calls += 1
        self.usage.input_tokens += call.input_tokens
        self.usage.output_tokens += call.output_tokens
        if self._on_call is not None:
            self._on_call(call)
        return text


class BedrockScoreRun(BaseModel):
    """One scored Bedrock model: its scores, its token use, its file."""

    model_id: str
    region: str
    scores: BackendScores
    usage: BedrockUsage
    partial_path: str
    input_price_per_mtok: float | None = None
    output_price_per_mtok: float | None = None

    @property
    def cost_usd(self) -> float | None:
        if self.input_price_per_mtok is None or self.output_price_per_mtok is None:
            return None
        return self.usage.cost_usd(self.input_price_per_mtok, self.output_price_per_mtok)

    def render_text(self) -> str:
        lines = [
            f"Bedrock model {self.model_id} in {self.region}",
            self.scores.render_text(),
            (
                f"  Token use (measured, as Bedrock reported it): "
                f"{self.usage.calls} call(s), {self.usage.input_tokens} input "
                f"and {self.usage.output_tokens} output token(s), "
                f"{self.usage.retries} throttling retr"
                f"{'y' if self.usage.retries == 1 else 'ies'}, "
                f"{self.usage.failed_calls} failed call(s)"
            ),
        ]
        cost = self.cost_usd
        if cost is not None:
            lines.append(
                f"  Cost at the prices given (${self.input_price_per_mtok}/M input, "
                f"${self.output_price_per_mtok}/M output): ${cost:.4f}"
            )
        else:
            lines.append(
                "  Cost: not computed; pass --input-price and --output-price "
                "(USD per million tokens, from the Bedrock pricing page)"
            )
        lines.append(f"  Partial results: {self.partial_path}")
        return "\n".join(lines)


def default_partial_path(model_id: str, now: datetime | None = None) -> Path:
    """Where a run's JSON lines go when no path is named."""
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", model_id)
    return Path("evaluation") / "runs" / f"bedrock-{safe}-{stamp}.jsonl"


def score_bedrock_model(
    model_id: str,
    region: str,
    baseline: Baseline,
    *,
    partial_path: str | Path,
    runtime_client: Any | None = None,
    max_tokens: int = 1024,
    input_price_per_mtok: float | None = None,
    output_price_per_mtok: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> BedrockScoreRun:
    """Score one Bedrock model on all three suites, recording token use.

    The same run as ``score_backend``, with the backend named
    ``bedrock:<model id>`` so its scores belong to that model and
    nothing else. Every answered call adds a ``model_call`` line
    (token counts only) to the partial-results file, and a last
    ``usage`` line carries the totals.
    """
    name = f"bedrock:{model_id}"
    partial = PartialResults(partial_path, name)
    client = BedrockModelClient(
        model_id,
        region,
        runtime_client=runtime_client,
        max_tokens=max_tokens,
        sleep=sleep,
        on_call=lambda call: partial.write(
            "model_call",
            input_tokens=call.input_tokens,
            output_tokens=call.output_tokens,
            attempts=call.attempts,
            stop_reason=call.stop_reason,
        ),
    )
    backend = LanguageModelBackend(client)
    backend.name = name
    scores = score_backend(backend, baseline, partial_path=partial_path)
    partial.write(
        "usage",
        calls=client.usage.calls,
        failed_calls=client.usage.failed_calls,
        input_tokens=client.usage.input_tokens,
        output_tokens=client.usage.output_tokens,
        retries=client.usage.retries,
        region=region,
    )
    return BedrockScoreRun(
        model_id=model_id,
        region=region,
        scores=scores,
        usage=client.usage,
        partial_path=str(partial_path),
        input_price_per_mtok=input_price_per_mtok,
        output_price_per_mtok=output_price_per_mtok,
    )
