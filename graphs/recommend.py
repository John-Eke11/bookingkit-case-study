"""The recommendation graph: Qwen plans, deterministic checks gate, GLM-5 reviews.

    plan ──> check ──> review ──> END (passed)
      ^        │          │
      └────────┴──────────┘  rework, while rounds remain

`check` is a node and not a tool the model may call. The checks are free, reproducible,
and cover the failures a model will not reliably notice, so running them is not a decision
worth delegating -- and a model that can choose whether to be checked is not checked.

The model reviews only what survives `check`, so the reviewer's context never contains a
defect a comparison would have caught.
"""
from __future__ import annotations

import json
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, StateGraph
from langgraph.types import Command

import config
from engine import review
from errors import MODEL_ERRORS
from graphs import llm
from graphs.schemas import Plan, Review


class PlanState(TypedDict, total=False):
    ctx: dict
    candidates: list[dict]
    insights: list[dict]
    response: dict | None
    round: int
    feedback: list[dict] | None
    review_status: str
    problems: list[dict]
    run_id: Annotated[str | None, lambda a, b: b]


def _plan(state: PlanState) -> Command:
    user = json.dumps(state["ctx"], indent=2, default=str)
    if state.get("feedback"):
        user += ("\n\nYour previous response was rejected on review. Fix these specific "
                 "problems and reissue the whole plan:\n"
                 + json.dumps(state["feedback"], indent=2, default=str))

    runnable = llm.structured("planner", Plan, ref_id=state.get("run_id"))
    try:
        out: Plan = runnable.invoke([("system", llm.prompt("planner")), ("human", user)])
    except MODEL_ERRORS as e:
        return Command(update={"review_status": "failed",
                               "problems": [{"kind": "planner_error",
                                             "what": f"{type(e).__name__}: {e}"[:200]}]},
                       goto=END)

    return Command(update={"response": out.model_dump()}, goto="check")


def _check(state: PlanState) -> Command:
    """Free and reproducible, so it runs before the paid reviewer sees anything."""
    det = review.check(state["candidates"], state["response"], state["insights"])
    if det["ok"]:
        return Command(goto="review")

    spent = state.get("round", 0) + 1
    exhausted = spent > config.MAX_REVIEW_ROUNDS
    return Command(
        update={"round": spent, "feedback": det["problems"],
                "problems": det["problems"],
                "review_status": "unresolved" if exhausted else "reworking"},
        goto=END if exhausted else "plan")


def _review(state: PlanState) -> Command:
    ctx = state["ctx"]
    user = json.dumps({"CANDIDATES": ctx["CANDIDATES"], "INSIGHTS": ctx["INSIGHTS"],
                       "GOALS": ctx["GOALS"], "SEASON": ctx["SEASON"],
                       "PLAN": state["response"]}, indent=2, default=str)

    runnable = llm.structured("reviewer", Review, ref_id=state.get("run_id"))
    try:
        out: Review = runnable.invoke(
            [("system", llm.prompt("reviewer")), ("human", user)])
    except MODEL_ERRORS as e:
        # A reviewer that cannot answer is a skipped gate, named as one, not a pass.
        return Command(update={"review_status": "skipped",
                               "problems": [{"kind": "reviewer_error",
                                             "what": f"{type(e).__name__}: {e}"[:200]}]},
                       goto=END)

    if out.passed:
        return Command(update={"review_status": "passed", "problems": []}, goto=END)

    problems = [p.model_dump() for p in out.problems]
    spent = state.get("round", 0) + 1
    exhausted = spent > config.MAX_REVIEW_ROUNDS
    return Command(
        update={"round": spent, "feedback": problems, "problems": problems,
                "review_status": "unresolved" if exhausted else "reworking"},
        goto=END if exhausted else "plan")


def build_graph():
    g = StateGraph(PlanState)
    g.add_node("plan", _plan)
    g.add_node("check", _check)
    g.add_node("review", _review)
    g.set_entry_point("plan")
    return g.compile()


GRAPH = build_graph()


def run(plan: dict, insights: list[dict], run_id: str | None = None) -> dict:
    """Same contract as engine.planner.run, so persist.finish is unchanged."""
    from engine.planner import context_for

    state: PlanState = {
        "ctx": context_for(plan, insights),
        "candidates": plan["candidates"],
        "insights": insights,
        "round": 0, "feedback": None, "review_status": "skipped", "problems": [],
        "run_id": run_id,
    }
    # Three nodes a round, plus a margin; LangGraph's default of 25 is not a bound here.
    limit = 3 * (config.MAX_REVIEW_ROUNDS + 1) + 4
    final = GRAPH.invoke(state, {"recursion_limit": limit})
    return {"response": final.get("response"),
            "review_status": final.get("review_status", "skipped"),
            "review_problems": final.get("problems", []),
            "context": final["ctx"]}
