"""Bedrock Converse wrapper. One client, structured output, model_calls logging."""
from __future__ import annotations

import json
import time
from typing import Any

import boto3

import config
import db

_client = None


def client():
    global _client
    if _client is None:
        _client = boto3.client("bedrock-runtime", region_name=config.AWS_REGION)
    return _client


def converse(role: str, system: str, user: str, schema: dict,
             max_tokens: int = 2048, workflow: str = "plan",
             ref_id: str | None = None) -> dict:
    """Force a schema-conforming JSON response. Returns {data, reasoning, usage, latency_ms}."""
    model_id = config.MODEL_FOR_ROLE[role]

    inference: dict[str, Any] = {"maxTokens": max_tokens}
    # Kimi K3 rejects the temperature field.
    if role not in config.ROLES_WITHOUT_TEMPERATURE:
        inference["temperature"] = 0

    t0 = time.monotonic()
    res = client().converse(
        modelId=model_id,
        system=[{"text": system}],
        messages=[{"role": "user", "content": [{"text": user}]}],
        inferenceConfig=inference,
        # The schema is a JSON string, and the field nests three deep.
        outputConfig={"textFormat": {"type": "json_schema", "structure": {
            "jsonSchema": {"name": role, "schema": json.dumps(schema)}}}},
    )
    latency_ms = int((time.monotonic() - t0) * 1000)

    blocks = res["output"]["message"]["content"]
    # A reasoning model returns two blocks; take the text one by search, not by index.
    text = next((b["text"] for b in blocks if "text" in b), None)
    reasoning = next((b["reasoningContent"]["reasoningText"]["text"]
                      for b in blocks if "reasoningContent" in b), None)
    usage = res.get("usage", {})

    log_call(workflow=workflow, ref_id=ref_id, role=role, model_id=model_id,
             usage=usage, latency_ms=latency_ms)

    stop = res.get("stopReason")
    if not text:
        # A reasoning model can spend the whole budget before emitting the text block.
        raise ValueError(
            f"{role} returned no text block (stopReason={stop}, "
            f"output_tokens={usage.get('outputTokens')}); raise max_tokens")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(
            f"{role} returned unparseable JSON (stopReason={stop}, "
            f"output_tokens={usage.get('outputTokens')}): {e}") from None
    return {"data": data, "reasoning": reasoning, "usage": usage,
            "latency_ms": latency_ms, "stop_reason": stop}


def log_call(*, workflow: str, role: str | None, model_id: str | None,
             usage: dict | None = None, latency_ms: int | None = None,
             ref_id: str | None = None, cached: bool = False) -> None:
    """Never raises: cost telemetry must not fail the request it measures."""
    try:
        db.execute(
            """insert into spreeblick.model_calls
                 (workflow, ref_id, role, model_id, input_tokens, output_tokens,
                  latency_ms, cached)
               values (%(w)s, %(r)s::uuid, %(role)s, %(m)s, %(i)s, %(o)s, %(l)s, %(c)s)""",
            {"w": workflow, "r": ref_id,
             "role": None if cached else role,
             "m": None if cached else model_id,
             "i": 0 if cached else (usage or {}).get("inputTokens"),
             "o": 0 if cached else (usage or {}).get("outputTokens"),
             "l": latency_ms, "c": cached},
        )
    except Exception as e:  # noqa: BLE001
        print(f"[bedrock] model_calls insert dropped: {e}")
