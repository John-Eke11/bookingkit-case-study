"""Token and latency telemetry as a callback, so graph nodes never import the recorder."""
from __future__ import annotations

import time
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult

from core import db


class ModelCallRecorder(BaseCallbackHandler):
    """Writes one spreeblick.model_calls row per model call, failed ones included.

    Never raises."""

    def __init__(self, workflow: str, role: str, model_id: str,
                 ref_id: str | None = None) -> None:
        self.workflow, self.role = workflow, role
        self.model_id, self.ref_id = model_id, ref_id
        self._started: dict[UUID, float] = {}

    def on_llm_start(self, serialized: dict[str, Any], prompts: list[str],
                     *, run_id: UUID, **kw: Any) -> None:
        # Claimed at call start so concurrent calls are timed in call order.
        self._started[run_id] = time.monotonic()

    on_chat_model_start = on_llm_start

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kw: Any) -> None:
        started = self._started.pop(run_id, None)
        latency_ms = int((time.monotonic() - started) * 1000) if started else None
        log_call(workflow=self.workflow, ref_id=self.ref_id, role=self.role,
                 model_id=self.model_id, usage=_usage(response),
                 latency_ms=latency_ms)

    def on_llm_error(self, error: BaseException, *, run_id: UUID, **kw: Any) -> None:
        started = self._started.pop(run_id, None)
        latency_ms = int((time.monotonic() - started) * 1000) if started else None
        log_call(workflow=self.workflow, ref_id=self.ref_id, role=self.role,
                 model_id=self.model_id, latency_ms=latency_ms, error=error_kind(error))


def error_kind(error: BaseException) -> str:
    """The exception class, plus the service's own code when it gives one."""
    code = getattr(error, "response", {}) or {}
    code = code.get("Error", {}).get("Code") if isinstance(code, dict) else None
    name = type(error).__name__
    return f"{name}:{code}" if code else name


def _usage(response: LLMResult) -> dict:
    """Bedrock reports usage in a few shapes depending on the path taken."""
    for generations in response.generations:
        for gen in generations:
            message = getattr(gen, "message", None)
            meta = getattr(message, "usage_metadata", None) or {}
            if meta:
                return {"inputTokens": meta.get("input_tokens"),
                        "outputTokens": meta.get("output_tokens")}
    llm_output = response.llm_output or {}
    usage = llm_output.get("usage") or llm_output.get("token_usage") or {}
    return {"inputTokens": usage.get("inputTokens") or usage.get("prompt_tokens"),
            "outputTokens": usage.get("outputTokens") or usage.get("completion_tokens")}


# Off for evals, so model_calls describes production runs only.
ENABLED = True


def log_call(*, workflow: str, role: str | None, model_id: str | None,
             usage: dict | None = None, latency_ms: int | None = None,
             ref_id: str | None = None, cached: bool = False,
             error: str | None = None) -> None:
    """Never raises: cost telemetry must not fail the thing it measures."""
    if not ENABLED:
        return
    try:
        db.execute(
            """insert into spreeblick.model_calls
                 (workflow, ref_id, role, model_id, input_tokens, output_tokens,
                  latency_ms, cached, error)
               values (%(w)s, %(r)s::uuid, %(role)s, %(m)s, %(i)s, %(o)s, %(l)s, %(c)s,
                       %(e)s)""",
            {"w": workflow, "r": ref_id,
             "role": None if cached else role,
             "m": None if cached else model_id,
             "i": 0 if cached else (usage or {}).get("inputTokens"),
             "o": 0 if cached else (usage or {}).get("outputTokens"),
             "l": latency_ms, "c": cached, "e": error},
        )
    except Exception as e:  # noqa: BLE001
        print(f"[telemetry] model_calls insert dropped: {e}")
