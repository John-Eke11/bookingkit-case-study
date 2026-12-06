"""One structured-output runnable per role.

`method="json_schema"` is not the library default but is the only path all four roles
share: Qwen3-32B returns None under `function_calling` (it has no tool-calling support),
and `json_mode` leaves the schema unenforced at the provider.
"""
from __future__ import annotations

import pathlib
from typing import TypeVar

from langchain_aws import ChatBedrockConverse
from pydantic import BaseModel

import config
from graphs.telemetry import ModelCallRecorder

PROMPTS = pathlib.Path(__file__).parent.parent / "prompts"

T = TypeVar("T", bound=BaseModel)

# Bedrock's own client retries twice, so this covers a call whose retries were exhausted.
MAX_RETRIES = 1

MAX_TOKENS = {"reader": 2048, "grounder": 1024, "planner": 4000, "reviewer": 8000}


def prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text()


def structured(role: str, schema: type[T], *, workflow: str = "plan",
               ref_id: str | None = None, include_raw: bool = False):
    """A runnable that takes messages and returns `schema`, with telemetry attached.

    include_raw returns {raw, parsed, parsing_error} instead, so a caller that needs token
    counts or has to tell a parse failure from a wrong answer can see both.
    """
    model_id = config.MODEL_FOR_ROLE[role]
    kwargs = {"model": model_id, "region_name": config.AWS_REGION,
              "max_tokens": MAX_TOKENS.get(role, 2048),
              "max_retries": MAX_RETRIES,
              "callbacks": [ModelCallRecorder(workflow, role, model_id, ref_id)]}
    # Kimi K3 rejects the temperature field; every other model accepts it.
    if role not in config.ROLES_WITHOUT_TEMPERATURE:
        kwargs["temperature"] = 0
    return ChatBedrockConverse(**kwargs).with_structured_output(
        schema, method="json_schema", include_raw=include_raw)
