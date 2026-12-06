"""Pydantic boundaries for every model call.

Three rules hold across all of them, each one measured rather than assumed:

- `reasoning` is declared first. Structured output is generated in field order, so a
  reasoning field placed last is written after the decision and can only justify it.
- No open `dict` fields. Bedrock's strict json_schema path returns `{}` for a mapping
  with open keys, silently losing the figures; a list of named values survives.
- Every classification is a Literal. Left as free text, GLM-5 named the same defect
  `false_negative`, `insufficient_justification` and `logic_mismatch` across three runs,
  which no eval can match on.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ProblemKind = Literal["unsupported_figure", "goal_as_commitment", "incoherent",
                      "promised_outcome", "omission"]


class Figure(BaseModel):
    """One numeric claim, named and valued exactly as it appears in the bundle."""

    name: str = Field(description="the field name this value came from")
    value: float


class Reading(BaseModel):
    """What the reader produces for one (experience, metric) bundle."""

    reasoning: str = Field(
        description="work through the figures before writing the reading")
    figures_used: list[Figure] = Field(
        description="every figure the reading states, named as given in the bundle")
    reading: str = Field(
        description="two or three sentences describing what the figures show")


class Verdict(BaseModel):
    """The grounder's answer. Verdict first: it costs 3.2x fewer output tokens than
    reasoning-first and changed one case in 28 (evals/grounder_eval.py)."""

    passed: bool = Field(description="true only if every figure and claim is supported")
    offending: str | None = Field(
        default=None, description="the exact phrase that fails, if any")
    why: str | None = Field(
        default=None, description="why it fails, in one sentence the reader can act on")


# The id comes first on these two, against the reasoning-first rule above, and the
# exception is measured. With reasoning first, Qwen wrote prose and then attached an id
# to it: one run cited another candidate's prices, another placed the same candidate in
# both selected and dropped. At item level the id is the subject the prose is about, so
# it has to be committed before the prose that describes it. Reasoning-first still holds
# for the plan as a whole, where there is no subject to anchor to.
class VerdictWithReasoning(BaseModel):
    """Only for evals/grounder_eval.py's field-order measurement; the grounder uses `Verdict`."""

    reasoning: str = Field(description="compare each claim to the sources")
    passed: bool
    offending: str | None = None
    why: str | None = None


class SelectedItem(BaseModel):
    candidate_id: str
    reasoning: str = Field(
        description="one or two sentences naming the figure this rests on")


class DroppedItem(BaseModel):
    candidate_id: str
    why: str = Field(description="one sentence; a figure that restates the finding "
                                 "is not a reason")


class ExperiencePlan(BaseModel):
    experience_id: str
    summary: str = Field(description="one sentence")
    selected: list[SelectedItem] = Field(default_factory=list)
    dropped: list[DroppedItem] = Field(default_factory=list)


class Plan(BaseModel):
    """The planner's whole response. Every candidate must appear exactly once."""

    reasoning: str = Field(
        description="work through the candidates, the insights and the goals")
    by_experience: list[ExperiencePlan]


class Problem(BaseModel):
    plan_item_id: str = Field(description="the candidate_id this is about")
    kind: ProblemKind
    what: str = Field(description="the specific text that is wrong")
    fix: str = Field(description="the specific change that would make it right")


class Review(BaseModel):
    """The reviewer's answer."""

    reasoning: str = Field(description="go through the checks in order before deciding")
    passed: bool
    problems: list[Problem] = Field(default_factory=list)
