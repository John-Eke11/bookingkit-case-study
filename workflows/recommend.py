"""The recommendation graph: Qwen plans, deterministic checks gate, GLM-5 reviews.

    plan ──> check ──> review ──> END (passed)
      ^        │          │
      └────────┴──────────┘  rework, while rounds remain

`check` is a node and not a tool the model may call. The checks are free, reproducible,
and cover the failures a model will not reliably notice, so running them is not a decision
worth delegating -- and a model that can choose whether to be checked is not checked.

The model reviews only what survives `check`, so the reviewer's context never contains a
defect a comparison would have caught.

Every status the graph ends on is one plan_runs.review_status accepts: passed, unresolved
or skipped. A planner that cannot produce a first plan raises, because there is no plan to
record and the run should fail with its real cause.
"""
from __future__ import annotations

import json
from typing import TypedDict

from langgraph.graph import END, StateGraph
from langgraph.types import Command

from core import config
from core.errors import API_ERRORS, PARSE_ERRORS
from guardrails import output_checks
from llm import client, prompts
from llm.schemas import Plan, Review

FINAL_STATUSES = frozenset({"passed", "unresolved", "skipped"})


class PlanState(TypedDict, total=False):
    ctx: dict
    candidates: list[dict]
    insights: list[dict]
    response: dict | None
    round: int
    feedback: list[dict] | None
    review_status: str
    problems: list[dict]
    run_id: str | None


def _for_review(response: dict) -> dict:
    """What the operator would see. The planner's scratchpad stays behind: a judge shown the
    author's reasoning grades the argument it was handed rather than the output."""
    return {k: v for k, v in response.items() if k != "reasoning"}


def reviewer_input(ctx: dict, response: dict) -> str:
    """The reviewer's whole input. The eval builds it with this function too."""
    return json.dumps({"CANDIDATES": ctx["CANDIDATES"], "INSIGHTS": ctx["INSIGHTS"],
                       "GOALS": ctx["GOALS"], "SEASON": ctx["SEASON"],
                       "PLAN": _for_review(response)}, indent=2, default=str)


def _plan(state: PlanState) -> Command:
    user = json.dumps(state["ctx"], indent=2, default=str)
    if state.get("feedback"):
        # Self-refine needs both halves: the problems alone name candidate ids and text the
        # planner can no longer see.
        user += ("\n\nYour previous plan was rejected. Here it is:\n"
                 + json.dumps(_for_review(state["response"]), indent=2, default=str)
                 + "\n\nFix these specific problems and reissue the whole plan. Change only "
                   "what a problem names; keep every other decision as it was:\n"
                 + json.dumps(state["feedback"], indent=2, default=str))

    try:
        out: Plan = client.invoke("planner", Plan,
                               [("system", prompts.prompt("planner")), ("human", user)],
                               ref_id=state.get("run_id"))
    except (API_ERRORS + PARSE_ERRORS) as e:
        if state.get("response") is None:
            raise
        # A rework round failed; the last plan and its known problems still stand.
        return Command(update={
            "review_status": "unresolved",
            "problems": [*state.get("problems", []),
                         {"kind": "planner_error",
                          "what": f"rework failed: {type(e).__name__}: {e}"[:200]}]},
            goto=END)

    return Command(update={"response": out.model_dump()}, goto="check")


def _rework_or_stop(state: PlanState, problems: list[dict]) -> Command:
    spent = state.get("round", 0) + 1
    exhausted = spent > config.MAX_REVIEW_ROUNDS
    return Command(update={"round": spent, "feedback": problems, "problems": problems,
                           "review_status": "unresolved"},
                   goto=END if exhausted else "plan")


def _check(state: PlanState) -> Command:
    """Free and reproducible, so it runs before the paid reviewer sees anything."""
    det = output_checks.check(state["candidates"], state["response"], state["insights"])
    if det["ok"]:
        return Command(goto="review")
    return _rework_or_stop(state, det["problems"])


def _review(state: PlanState) -> Command:
    user = reviewer_input(state["ctx"], state["response"])
    try:
        out: Review = client.invoke("reviewer", Review,
                                 [("system", prompts.prompt("reviewer")), ("human", user)],
                                 ref_id=state.get("run_id"))
    except (API_ERRORS + PARSE_ERRORS) as e:
        # A reviewer that cannot answer is a skipped gate, named as one, not a pass.
        return Command(update={"review_status": "skipped",
                               "problems": [{"kind": "reviewer_error",
                                             "what": f"{type(e).__name__}: {e}"[:200]}]},
                       goto=END)

    if out.passed and not out.problems:
        return Command(update={"review_status": "passed", "problems": []}, goto=END)
    # A pass that still lists problems is contradictory; the problems are treated as real.
    problems = [p.model_dump() for p in out.problems]
    if not problems:
        # Nothing to fix, so a rework round would only repeat the plan.
        return Command(update={"review_status": "unresolved",
                               "problems": [{"kind": "reviewer_error",
                                             "what": "failed the plan without naming a "
                                                     "problem"}]},
                       goto=END)
    return _rework_or_stop(state, problems)


def build_graph():
    g = StateGraph(PlanState)
    g.add_node("plan", _plan)
    g.add_node("check", _check)
    g.add_node("review", _review)
    g.set_entry_point("plan")
    return g.compile()


GRAPH = build_graph()


def run(plan: dict, insights: list[dict], run_id: str | None = None) -> dict:
    """Same contract as the planner it replaced, so plan_runs.finish is unchanged."""
    from workflows.planner_context import context_for

    state: PlanState = {
        "ctx": context_for(plan, insights),
        "candidates": plan["candidates"],
        "insights": insights,
        "response": None, "round": 0, "feedback": None,
        "review_status": "skipped", "problems": [], "run_id": run_id,
    }
    # Three nodes a round plus a margin. LangGraph's default is not a bound for this graph.
    limit = 3 * (config.MAX_REVIEW_ROUNDS + 1) + 4
    final = GRAPH.invoke(state, {"recursion_limit": limit})
    status = final.get("review_status", "skipped")
    if status not in FINAL_STATUSES:
        raise RuntimeError(f"graph ended on review_status={status!r}, which "
                           f"plan_runs.review_status does not accept")
    return {"response": final["response"], "review_status": status,
            "review_problems": final.get("problems", []), "context": final["ctx"]}
