"""The prompt for each role, read from prompts/, and the versions a run records."""
from __future__ import annotations

import functools
import hashlib
import pathlib

from core import config

PROMPTS = pathlib.Path(__file__).parent.parent / "prompts"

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
