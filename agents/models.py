"""One structured-output runnable per role.

`method="json_schema"` is not the library default but is the only path all four roles
share: Qwen3-32B returns None under `function_calling` (it has no tool-calling support),
and `json_mode` leaves the schema unenforced at the provider.

Transport failures are retried in exactly one place, botocore, with backoff and jitter.
The graphs never retry an API error themselves: by the time one reaches a node, the client
has already spent its attempts, and a second layer would multiply them.
"""
from __future__ import annotations

import functools
import hashlib
import pathlib
from typing import TypeVar

from botocore.config import Config
from langchain_aws import ChatBedrockConverse
from pydantic import BaseModel

from agents.telemetry import ModelCallRecorder
from core import config

PROMPTS = pathlib.Path(__file__).parent.parent / "prompts"

T = TypeVar("T", bound=BaseModel)

# total_max_attempts counts the first request, unlike max_attempts, whose meaning changes
# with the retry mode. Standard mode backs off with jitter and retries throttling.
TRANSPORT = Config(retries={"mode": "standard", "total_max_attempts": 3},
                   connect_timeout=10, read_timeout=120)

MAX_TOKENS = {"reader": 2048, "grounder": 1024, "planner": 4000, "reviewer": 8000}


@functools.cache
def prompt(name: str) -> str:
    return (PROMPTS / f"{name}.md").read_text()


# The prompt each role is given.
PROMPT_FOR_ROLE = {"reader": "reader-plan", "grounder": "grounder",
                   "planner": "planner", "reviewer": "reviewer"}


def versions() -> dict:
    """What produced a run: a short hash of each role's prompt, and each role's model."""
    return {"prompts": {role: hashlib.sha256(prompt(name).encode()).hexdigest()[:12]
                        for role, name in PROMPT_FOR_ROLE.items()},
            "models": dict(config.MODEL_FOR_ROLE)}


@functools.cache
def _runnable(model_id: str, role: str, schema: type[BaseModel], include_raw: bool):
    """Built once per binding. Keyed on model_id so an eval's override takes effect."""
    kwargs = {"model": model_id, "region_name": config.AWS_REGION,
              "max_tokens": MAX_TOKENS.get(role, 2048), "config": TRANSPORT}
    # Kimi K3 rejects the temperature field; every other model accepts it.
    if role not in config.ROLES_WITHOUT_TEMPERATURE:
        kwargs["temperature"] = 0
    return ChatBedrockConverse(**kwargs).with_structured_output(
        schema, method="json_schema", include_raw=include_raw)


def invoke(role: str, schema: type[T], messages: list, *, workflow: str = "plan",
           ref_id: str | None = None, include_raw: bool = False):
    """Call `role` and return `schema` (or {raw, parsed, parsing_error} with include_raw).

    Telemetry is attached per call rather than at construction, so one client serves every
    run and each call is still attributed to its own run.
    """
    model_id = config.MODEL_FOR_ROLE[role]
    recorder = ModelCallRecorder(workflow, role, model_id, ref_id)
    return _runnable(model_id, role, schema, include_raw).invoke(
        messages, config={"callbacks": [recorder]})
