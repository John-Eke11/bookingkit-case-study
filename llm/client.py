"""One structured-output model call per role, on Bedrock."""
from __future__ import annotations

import functools
from typing import TypeVar

from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from pydantic import BaseModel

from core import config
from llm.telemetry import ModelCallRecorder

T = TypeVar("T", bound=BaseModel)

# Retries and timeouts for Bedrock calls.
TRANSPORT = Config(retries={"mode": "standard", "total_max_attempts": 3},
                   connect_timeout=10, read_timeout=120)

MAX_TOKENS = {"reader": 2048, "grounder": 1024, "planner": 4000, "reviewer": 8000}


@functools.cache
def _runnable(model_id: str, role: str, schema: type[BaseModel], include_raw: bool):
    """The structured-output model for a role, cached."""
    kwargs = {"model": model_id, "region_name": config.AWS_REGION,
              "max_tokens": MAX_TOKENS.get(role, 2048), "config": TRANSPORT}
    if role not in config.ROLES_WITHOUT_TEMPERATURE:
        kwargs["temperature"] = 0
    return ChatBedrockConverse(**kwargs).with_structured_output(
        schema, method="json_schema", include_raw=include_raw)


def invoke(role: str, schema: type[T], messages: list, *, workflow: str = "plan",
           ref_id: str | None = None, include_raw: bool = False):
    """Call a role's model and return the parsed schema."""
    model_id = config.MODEL_FOR_ROLE[role]
    recorder = ModelCallRecorder(workflow, role, model_id, ref_id)
    return _runnable(model_id, role, schema, include_raw).invoke(
        messages, config={"callbacks": [recorder]})
