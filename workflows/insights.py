"""The insight graph: Qwen reads one metric bundle, GLM-5 grounds it, bounded retry.

    read ──> check ──> ground ──> END (grounded)
      ^        │          │
      └────────┴──────────┘  only while attempts remain

Routing is a comparison on state, never a model's choice. Each failure class has one
response:

    a claimed figure is not in the bundle -> re-read, naming the figure (no model call)
    grounder rejects the narrative        -> re-read, with the grounder's reason
    response does not fit the schema      -> re-read, told only that the format was wrong
    API error                             -> stop; the client already retried it

`check` compares the reader's structured `figures_used` with the bundle, exactly. It does
not scan the prose: on the 16 real readings a numeral scan flagged one that the grounder
correctly passed ("the only slot below 50%"), while the structured comparison flagged none.

An ungrounded bundle degrades to a dropped insight rather than failing the plan. Retries
are also drawn from one budget shared by every bundle in the run, so the 16-way fan-out
cannot multiply a bad day into 16 times the retries, and `quality` marks a run degraded
when too few bundles were grounded.
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypedDict

from langgraph.graph import END, StateGraph
from langgraph.types import Command

from core import config
from core.errors import API_ERRORS, PARSE_ERRORS
from guardrails import output_checks
from llm import client, prompts
from llm.schemas import Figure, Reading, Verdict

FORMAT_FEEDBACK = ("Your previous response did not match the required JSON structure. "
                   "Return exactly one object with the fields described.")


class RetryBudget:
    """Retries shared by every bundle in one run. Safe across the fan-out's threads."""

    def __init__(self, total: int) -> None:
        self.total, self.spent, self.refused = total, 0, 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        with self._lock:
            if self.spent >= self.total:
                self.refused += 1
                return False
            self.spent += 1
            return True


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
    error: str | None
    reading: str | None
    figures_used: list[Figure]
    reasoning: str | None
    grounded: bool
    run_id: str | None
    budget: RetryBudget | None


def _retry_or_stop(state: InsightState, **update: Any) -> Command:
    """A lookup on the attempt count and the run's budget, not a judgement call."""
    spent = state.get("attempt", 0) + 1
    if spent > config.VERIFIER_MAX_RETRIES:
        return Command(update={"attempt": spent, **update}, goto=END)
    budget = state.get("budget")
    if budget is not None and not budget.take():
        return Command(update={"attempt": spent, **update,
                               "error": "the run's retry budget is spent"}, goto=END)
    return Command(update={"attempt": spent, **update}, goto="read")


def _stop(error: Exception) -> Command:
    return Command(update={"error": f"{type(error).__name__}: {error}"[:200]}, goto=END)


def _read(state: InsightState) -> Command:
    """Write the reading. Feedback is the grounder's reason or a format note, nothing else."""
    user = json.dumps({"EXPERIENCE": state["experience"], "METRIC": state["metric"],
                       "FIGURES": state["figures"], **state.get("extra", {})},
                      indent=2, default=str)
    if state.get("feedback"):
        user += f"\n\nYour previous reading was rejected. Fix this and rewrite:\n{state['feedback']}"

    try:
        out: Reading = client.invoke(
            "reader", Reading,
            [("system", prompts.prompt("reader-plan")), ("human", user)],
            ref_id=state.get("run_id"))
    except API_ERRORS as e:
        return _stop(e)
    except PARSE_ERRORS:
        return _retry_or_stop(state, feedback=FORMAT_FEEDBACK)

    return Command(update={"reading": out.reading, "figures_used": out.figures_used,
                           "reasoning": out.reasoning},
                   goto="check")


def _check(state: InsightState) -> Command:
    """Every figure the reader says it used must be in the bundle. Free, so it runs first."""
    claimed = " ".join(f"{f.value:g}" for f in state.get("figures_used", []))
    invented = output_checks.invented_numerals(claimed, state["sources"])
    if not invented:
        return Command(goto="ground")
    return _retry_or_stop(state, feedback=(
        f"figures_used lists values that are not in FIGURES: {', '.join(invented)}. "
        "List only values that appear in FIGURES, exactly as given, and state no other "
        "number in the reading."))


def grounder_input(sources: list[Any], narrative: str | None) -> str:
    """The grounder's whole input. The eval builds it with this function too."""
    return json.dumps({"SOURCE_VALUES": sources, "NARRATIVE": narrative},
                      indent=2, default=str)


def _ground(state: InsightState) -> Command:
    """Judge the narrative the operator will read, against the bundle alone.

    Neither the reader's reasoning nor its own list of figures crosses: the grounder judges
    the artifact, not the author's account of it.
    """
    user = grounder_input(state["sources"], state.get("reading"))

    try:
        out: Verdict = client.invoke(
            "grounder", Verdict,
            [("system", prompts.prompt("grounder")), ("human", user)],
            ref_id=state.get("run_id"))
    except API_ERRORS as e:
        return _stop(e)
    except PARSE_ERRORS as e:
        # The reading may be fine; the verdict is what failed. Re-reading would spend a
        # reader call to fix the grounder's output, so stop and record it instead.
        return _stop(e)

    if out.passed:
        return Command(update={"grounded": True}, goto=END)

    reason = out.why or out.offending or "the grounder rejected it without a reason"
    if out.offending and out.why:
        reason = f'"{out.offending}": {out.why}'
    return _retry_or_stop(state, feedback=reason, reasoning=reason)


def build_graph():
    g = StateGraph(InsightState)
    g.add_node("read", _read)
    g.add_node("check", _check)
    g.add_node("ground", _ground)
    g.set_entry_point("read")
    return g.compile()


GRAPH = build_graph()

# Three nodes an attempt plus a margin. LangGraph's default is not a bound for this graph.
RECURSION_LIMIT = 3 * (config.VERIFIER_MAX_RETRIES + 1) + 4


def _run_one(state: InsightState) -> dict:
    final = GRAPH.invoke(state, {"recursion_limit": RECURSION_LIMIT})
    grounded = bool(final.get("grounded"))
    return {"experience_id": final["experience_id"], "experience": final["experience"],
            "metric": final["metric"],
            "reading": final.get("reading") if grounded else None,
            "figures_used": ({f.name: f.value for f in final.get("figures_used", [])}
                             if grounded else {}),
            "reasoning": final.get("error") or final.get("reasoning"),
            "grounded": grounded,
            "attempts": final.get("attempt", 0) + 1}


def build(plan: dict, run_id: str | None = None,
          budget: RetryBudget | None = None) -> list[dict]:
    """One insight per (experience, metric), fanned out. Ungrounded ones are dropped.

    A thread pool rather than LangGraph's Send: each bundle is independent, never merges
    state with another, and is invoked as its own small graph, so a fan-out node would add
    a reducer and a parent graph without changing what runs.
    """
    from workflows.insight_bundles import jobs_for

    states: list[InsightState] = [
        {"experience_id": e["id"], "experience": e["title"], "metric": metric,
         "figures": figures, "extra": extra, "sources": sources,
         "attempt": 0, "feedback": None, "error": None, "grounded": False,
         "run_id": run_id, "budget": budget}
        for e, metric, figures, extra, sources in jobs_for(plan)
    ]
    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(_run_one, states))


def quality(insights: list[dict], budget: RetryBudget | None = None) -> dict:
    """How much of the run's evidence survived grounding, and whether that is too little."""
    total = len(insights)
    grounded = sum(1 for i in insights if i.get("grounded"))
    share = round(grounded / total, 3) if total else None
    reasons = []
    if share is not None and share < config.MIN_GROUNDED_SHARE:
        reasons.append(f"only {grounded} of {total} insights were grounded; "
                       f"the floor is {config.MIN_GROUNDED_SHARE:.0%}")
    if budget is not None and budget.refused:
        reasons.append(f"the retry budget of {budget.total} ran out; "
                       f"{budget.refused} retries were refused")
    return {"insights_total": total, "insights_grounded": grounded,
            "grounded_share": share,
            "retries_spent": budget.spent if budget else None,
            "retry_budget": budget.total if budget else None,
            "degraded": bool(reasons), "reasons": reasons}
