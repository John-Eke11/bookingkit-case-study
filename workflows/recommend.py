"""Recommend workflow: the planner picks candidates, checks run, the reviewer reviews.

    plan ──> check ──> review ──> END
      ^        │          │
      └────────┴──────────┘  rework while rounds remain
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
    typed_names: list[str]
    run_id: str | None


def _for_review(response: dict) -> dict:
    """The plan without the planner's reasoning field."""
    return {k: v for k, v in response.items() if k != "reasoning"}


def reviewer_input(ctx: dict, response: dict) -> str:
    """The reviewer's input."""
    return json.dumps({"CANDIDATES": ctx["CANDIDATES"], "INSIGHTS": ctx["INSIGHTS"],
                       "GOALS": ctx["GOALS"], "SEASON": ctx["SEASON"],
                       "PLAN": _for_review(response)}, indent=2, default=str)


def _plain(response: dict) -> dict:
    """The plan with every field the operator reads in plain text."""
    for e in response.get("by_experience", []):
        e["summary"] = output_checks.plain_text(e.get("summary"))
        e["goal"] = output_checks.plain_text(e.get("goal"))
        for s in e.get("selected", []):
            s["reasoning"] = output_checks.plain_text(s.get("reasoning"))
        for d in e.get("dropped", []):
            d["why"] = output_checks.plain_text(d.get("why"))
    return response


def _plan(state: PlanState) -> Command:
    user = json.dumps(state["ctx"], indent=2, default=str)
    if state.get("feedback"):
        # Rework: previous plan plus the problems found.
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
        # Rework failed: keep the last plan as unresolved.
        return Command(update={
            "review_status": "unresolved",
            "problems": [*state.get("problems", []),
                         {"kind": "planner_error",
                          "what": f"rework failed: {type(e).__name__}: {e}"[:200]}]},
            goto=END)

    return Command(update={"response": _plain(out.model_dump())}, goto="check")


def _rework_or_stop(state: PlanState, problems: list[dict]) -> Command:
    spent = state.get("round", 0) + 1
    exhausted = spent > config.MAX_REVIEW_ROUNDS
    return Command(update={"round": spent, "feedback": problems, "problems": problems,
                           "review_status": "unresolved"},
                   goto=END if exhausted else "plan")


def _check(state: PlanState) -> Command:
    """Check node: deterministic checks on the plan."""
    det = output_checks.check(state["candidates"], state["response"], state["insights"],
                              state.get("typed_names", ()), state["ctx"].get("GOALS", []))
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
        # Reviewer error: mark the review skipped.
        return Command(update={"review_status": "skipped",
                               "problems": [{"kind": "reviewer_error",
                                             "what": f"{type(e).__name__}: {e}"[:200]}]},
                       goto=END)

    if out.passed and not out.problems:
        return Command(update={"review_status": "passed", "problems": []}, goto=END)
    problems = [p.model_dump() for p in out.problems]
    if not problems:
        # Failed without problems: no rework.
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


def _typed_names(plan: dict) -> list[str]:
    """Experience titles and channel names, which people typed."""
    names = [e.get("title") for e in plan.get("experiences", [])]
    names += [c.get("name") for m in plan.get("experience_metrics", [])
              for c in m.get("channels") or []]
    return sorted({n for n in names if n})


def run(plan: dict, insights: list[dict], run_id: str | None = None) -> dict:
    """Run the workflow and return the plan and its review status."""
    from workflows.planner_context import context_for

    state: PlanState = {
        "ctx": context_for(plan, insights),
        "candidates": plan["candidates"],
        "insights": insights,
        "response": None, "round": 0, "feedback": None,
        "review_status": "skipped", "problems": [], "run_id": run_id,
        "typed_names": _typed_names(plan),
    }
    # Three nodes per round plus a margin.
    limit = 3 * (config.MAX_REVIEW_ROUNDS + 1) + 4
    final = GRAPH.invoke(state, {"recursion_limit": limit})
    status = final.get("review_status", "skipped")
    if status not in FINAL_STATUSES:
        raise RuntimeError(f"graph ended on review_status={status!r}, which "
                           f"plan_runs.review_status does not accept")
    return {"response": final["response"], "review_status": status,
            "review_problems": final.get("problems", []), "goals": state["ctx"]["GOALS"]}
