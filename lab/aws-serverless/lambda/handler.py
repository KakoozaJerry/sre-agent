"""The Bedrock scoring lab's Lambda harness (lab/aws-serverless).

In plain words: the laptop runs the sre-agent's scoring as usual,
and its Bedrock client sends each Converse request here instead of
straight to Bedrock. This function checks the request, calls the
Bedrock Converse API with its own narrow role, and returns the
answer in the same shape Bedrock does. It adds three things a
laptop call does not have:

- **Caps.** Only the allowed models, at most ``MAX_PROMPT_CHARS``
  characters of prompt and at most ``MAX_OUTPUT_TOKENS`` tokens of
  reply per call.
- **No text is kept.** The log line for a call carries the model,
  the token counts, the stop reason and the time taken. No prompt
  and no reply is logged or stored.
- **Optional results.** When ``RESULTS_BUCKET`` is set, each call's
  token counts, and a run's scores sent with ``record_scores``, are
  written to that private bucket as small JSON files.

Only the Python standard library and boto3 are used; both ship
with the Lambda Python runtime, so nothing has to be packaged.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import boto3

_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")
_SAFE_KEY = re.compile(r"^[A-Za-z0-9_]{1,40}$")

_bedrock: Any = None
_s3: Any = None


def _settings() -> dict[str, Any]:
    allowed = [m.strip() for m in os.environ.get("ALLOWED_MODEL_IDS", "").split(",") if m.strip()]
    return {
        "allowed": allowed,
        "max_prompt_chars": int(os.environ.get("MAX_PROMPT_CHARS", "12000")),
        "max_output_tokens": int(os.environ.get("MAX_OUTPUT_TOKENS", "700")),
        "bucket": os.environ.get("RESULTS_BUCKET", "").strip(),
    }


def _bedrock_client() -> Any:
    global _bedrock
    if _bedrock is None:
        _bedrock = boto3.client("bedrock-runtime")
    return _bedrock


def _s3_client() -> Any:
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3")
    return _s3


def _refuse(code: str, message: str) -> dict[str, Any]:
    """An error the caller's Bedrock client reads like a Bedrock error."""
    return {"error": {"Code": code, "Message": message}}


def _log(**fields: Any) -> None:
    """One JSON log line. Callers pass counts and ids only, never text."""
    print(json.dumps({"lab": "bedrock-scoring", **fields}, sort_keys=True))


def _put_json(bucket: str, key: str, body: dict[str, Any]) -> None:
    _s3_client().put_object(
        Bucket=bucket,
        Key=key,
        Body=json.dumps(body, sort_keys=True).encode("utf-8"),
        ContentType="application/json",
    )


def _run_id(event: dict[str, Any]) -> str:
    run_id = event.get("run_id", "")
    if isinstance(run_id, str) and _SAFE_ID.match(run_id):
        return run_id
    return "unnamed"


def _prompt_chars(messages: Any) -> int | None:
    """Total characters of text in the messages, or None if the shape is wrong."""
    if not isinstance(messages, list) or not messages:
        return None
    total = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            return None
        content = message.get("content")
        if not isinstance(content, list) or not content:
            return None
        for block in content:
            if not isinstance(block, dict) or set(block) != {"text"}:
                return None
            if not isinstance(block["text"], str):
                return None
            total += len(block["text"])
    return total


def converse(event: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    model_id = event.get("modelId")
    if not isinstance(model_id, str) or model_id not in settings["allowed"]:
        return _refuse("AccessDeniedException", "this model is not allowed in the scoring lab")
    chars = _prompt_chars(event.get("messages"))
    if chars is None:
        return _refuse("ValidationException", "messages must be text blocks only")
    if chars > settings["max_prompt_chars"]:
        return _refuse(
            "ValidationException",
            f"the prompt is {chars} characters; the lab allows {settings['max_prompt_chars']}",
        )
    config = event.get("inferenceConfig") or {}
    if not isinstance(config, dict):
        return _refuse("ValidationException", "inferenceConfig must be an object")
    requested = config.get("maxTokens", settings["max_output_tokens"])
    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
        return _refuse("ValidationException", "maxTokens must be a whole number of at least 1")
    inference = {"maxTokens": min(requested, settings["max_output_tokens"])}
    temperature = config.get("temperature")
    if isinstance(temperature, (int, float)) and not isinstance(temperature, bool):
        inference["temperature"] = float(temperature)

    started = time.monotonic()
    try:
        response = _bedrock_client().converse(
            modelId=model_id, messages=event["messages"], inferenceConfig=inference
        )
    except Exception as exc:  # noqa: BLE001 - every failure is answered, never raised
        error = getattr(exc, "response", {}) or {}
        code = str(error.get("Error", {}).get("Code", "")) or "InternalServerException"
        _log(event="converse_failed", model_id=model_id, error_code=code)
        # The message is not passed on: a validation message can quote the input.
        return _refuse(code, f"Bedrock answered {code}")
    elapsed_ms = int((time.monotonic() - started) * 1000)

    usage = response.get("usage") or {}
    record = {
        "model_id": model_id,
        "input_tokens": int(usage.get("inputTokens", 0) or 0),
        "output_tokens": int(usage.get("outputTokens", 0) or 0),
        "stop_reason": str(response.get("stopReason", ""))[:40],
        "latency_ms": elapsed_ms,
        "max_tokens": inference["maxTokens"],
    }
    _log(event="converse", run_id=_run_id(event), **record)
    if settings["bucket"]:
        now = datetime.now(UTC)
        key = (
            f"runs/{_run_id(event)}/calls/"
            f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{uuid.uuid4().hex[:8]}.json"
        )
        _put_json(settings["bucket"], key, {"at": now.isoformat(), **record})

    return {
        "output": response.get("output", {}),
        "usage": {
            "inputTokens": record["input_tokens"],
            "outputTokens": record["output_tokens"],
            "totalTokens": record["input_tokens"] + record["output_tokens"],
        },
        "stopReason": record["stop_reason"],
    }


def _plain_value(value: Any) -> bool:
    """A number, true/false, or a short id: nothing that can hold text."""
    if isinstance(value, (bool, int, float)):
        return True
    return isinstance(value, str) and bool(_SAFE_ID.match(value))


def record_scores(event: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Store a run's scores: flat numbers, booleans and short ids only."""
    if not settings["bucket"]:
        return _refuse("ValidationException", "the results bucket is turned off")
    scores = event.get("scores")
    if not isinstance(scores, dict) or not scores or len(scores) > 50:
        return _refuse("ValidationException", "scores must be a flat object of up to 50 entries")
    clean: dict[str, Any] = {}
    for key, value in scores.items():
        if not isinstance(key, str) or not _SAFE_KEY.match(key):
            return _refuse("ValidationException", "score names are letters, digits and _ only")
        if not _plain_value(value):
            return _refuse(
                "ValidationException", f"score {key} must be a number, true/false or a short id"
            )
        clean[key] = value
    run_id = _run_id(event)
    _put_json(
        settings["bucket"],
        f"runs/{run_id}/scores.json",
        {"at": datetime.now(UTC).isoformat(), "run_id": run_id, "scores": clean},
    )
    _log(event="scores_recorded", run_id=run_id, entries=len(clean))
    return {"stored": f"runs/{run_id}/scores.json"}


def handler(event: Any, context: Any = None) -> dict[str, Any]:
    if not isinstance(event, dict):
        return _refuse("ValidationException", "the request must be a JSON object")
    settings = _settings()
    action = event.get("action", "converse")
    if action == "converse":
        return converse(event, settings)
    if action == "record_scores":
        return record_scores(event, settings)
    return _refuse("ValidationException", "action must be converse or record_scores")
