"""Pydantic boundaries for every model call.
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ProblemKind = Literal["unsupported_figure", "incoherent",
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


class VerdictWithReasoning(BaseModel):
    """Only for evals/grounder_eval.py's field-order measurement; the grounder uses `Verdict`."""

    reasoning: str = Field(description="compare each claim to the sources")
    passed: bool
    offending: str | None = None
    why: str | None = None


# Item-level schemas put candidate_id before the reasoning.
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
    goal: str = Field(default="", description="one or two sentences: your goal against last "
                                              "year, and which selected proposals work on "
                                              "it; empty when the experience has no goal")


class Plan(BaseModel):
    """The planner's whole response. Every candidate must appear exactly once."""

    reasoning: str = Field(
        description="work through the candidates, the insights and the goals")
    by_experience: list[ExperiencePlan]


class Problem(BaseModel):
    plan_item_id: str = Field(description="the candidate_id this is about, or the "
                                          "experience_id for a goal note")
    kind: ProblemKind
    what: str = Field(description="the specific text that is wrong")
    fix: str = Field(description="the specific change that would make it right")


class Review(BaseModel):
    """The reviewer's answer."""

    reasoning: str = Field(description="go through the checks in order before deciding")
    passed: bool
    problems: list[Problem] = Field(default_factory=list)
