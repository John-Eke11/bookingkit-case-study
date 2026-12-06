"""The insight graph: Qwen reads one metric bundle, GLM-5 grounds it, bounded retry.

    read ──> ground ──> END (grounded)
      ^         │
      └─────────┘  only while attempts remain; the grounder's own reason is the feedback

Routing is a comparison on state, never a model's choice. An ungrounded bundle degrades
to a dropped insight rather than failing the plan.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any, TypedDict

from langgraph.graph import END, StateGraph
from langgraph.types import Command

import config
from errors import MODEL_ERRORS
from graphs import llm
from graphs.schemas import Figure, Reading, Verdict


class InsightState(TypedDict, total=False):
    """One (experience, metric) bundle on its way to a grounded reading."""

    experience_id: str
    experience: str
    metric: str
    figures: list[dict]
    extra: dict
    sources: list[Any]
    attempt: int
    feedback: str | None
    reading: str | None
    figures_used: list[Figure]
    reasoning: str | None
    grounded: bool
    run_id: Annotated[str | None, lambda a, b: b]


def _read(state: InsightState) -> Command:
    """Write the reading. The grounder's last reason, if any, is the only feedback."""
    user = json.dumps({"EXPERIENCE": state["experience"], "METRIC": state["metric"],
                       "FIGURES": state["figures"], **state.get("extra", {})},
                      indent=2, default=str)
    if state.get("feedback"):
        user += ("\n\nYour previous reading was rejected by the grounder for this "
                 f"reason. Fix it and rewrite:\n{state['feedback']}")

    runnable = llm.structured("reader", Reading, ref_id=state.get("run_id"))
    try:
        out = runnable.invoke([("system", llm.prompt("reader-plan")), ("human", user)])
    except MODEL_ERRORS as e:
        return Command(update={"feedback": f"{type(e).__name__}: {e}"[:160],
                               "attempt": state.get("attempt", 0) + 1},
                       goto=_after_failure(state))

    return Command(update={"reading": out.reading, "figures_used": out.figures_used,
                           "reasoning": out.reasoning},
                   goto="ground")


def _ground(state: InsightState) -> Command:
    """Check the reading against its own sources. The reader's reasoning does not cross."""
    user = json.dumps({
        "SOURCE_VALUES": state["sources"],
        "FIGURES_CLAIMED": [{"name": f.name, "value": f.value}
                            for f in state.get("figures_used", [])],
        "NARRATIVE": state.get("reading"),
    }, indent=2, default=str)

    runnable = llm.structured("grounder", Verdict, ref_id=state.get("run_id"))
    try:
        out: Verdict = runnable.invoke(
            [("system", llm.prompt("grounder")), ("human", user)])
    except MODEL_ERRORS as e:
        return Command(update={"feedback": f"{type(e).__name__}: {e}"[:160],
                               "attempt": state.get("attempt", 0) + 1},
                       goto=_after_failure(state))

    if out.passed:
        return Command(update={"grounded": True}, goto=END)

    reason = out.why or out.offending or "the grounder rejected it without a reason"
    return Command(update={"feedback": reason, "attempt": state.get("attempt", 0) + 1,
                           "reasoning": reason},
                   goto=_after_failure(state))


def _after_failure(state: InsightState) -> str:
    """A lookup on the attempt count, not a judgement call."""
    spent = state.get("attempt", 0) + 1
    return "read" if spent <= config.VERIFIER_MAX_RETRIES else END


def build_graph():
    g = StateGraph(InsightState)
    g.add_node("read", _read)
    g.add_node("ground", _ground)
    g.set_entry_point("read")
    return g.compile()


GRAPH = build_graph()


def _run_one(state: InsightState) -> dict:
    final = GRAPH.invoke(state, {"recursion_limit": 2 * (config.VERIFIER_MAX_RETRIES + 1) + 4})
    grounded = bool(final.get("grounded"))
    return {"experience_id": final["experience_id"], "experience": final["experience"],
            "metric": final["metric"],
            "reading": final.get("reading") if grounded else None,
            "figures_used": ({f.name: f.value for f in final.get("figures_used", [])}
                             if grounded else {}),
            "reasoning": final.get("reasoning"),
            "grounded": grounded,
            "attempts": final.get("attempt", 0) + 1}


def build(plan: dict, run_id: str | None = None) -> list[dict]:
    """One insight per (experience, metric), fanned out. Ungrounded ones are dropped."""
    from engine.insights import jobs_for

    states: list[InsightState] = [
        {"experience_id": e["id"], "experience": e["title"], "metric": metric,
         "figures": figures, "extra": extra, "sources": sources,
         "attempt": 0, "feedback": None, "grounded": False, "run_id": run_id}
        for e, metric, figures, extra, sources in jobs_for(plan)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_run_one, states))
