"""Insights workflow: the reader writes an insight per metric bundle, the grounder checks it.

    read ──> check ──> ground ──> END
      ^        │          │
      └────────┴──────────┘  retry while attempts remain
"""
from __future__ import annotations

import json
import threading
from collections.abc import Callable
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
    """Retries shared by every bundle in a run. Thread-safe."""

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
    """State for one bundle."""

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
    """Retry if attempts and budget remain, else stop."""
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
    """Reader node: write the reading."""
    user = json.dumps({"EXPERIENCE": state["experience"], "METRIC": state["metric"],
                       "FIGURES": state["figures"], **state.get("extra", {})},
                      indent=2, default=str)
    if state.get("feedback") and state["feedback"] != FORMAT_FEEDBACK and state.get("reading"):
        previous = {"reading": state["reading"],
                    "figures_used": [f.model_dump() for f in state.get("figures_used", [])]}
        user += ("\n\nYour previous reading was rejected. Here it is:\n"
                 + json.dumps(previous, indent=2, default=str)
                 + "\n\nRewrite it to fix this problem, and keep what was right:\n"
                 + state["feedback"])
    elif state.get("feedback"):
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

    return Command(update={"reading": output_checks.plain_text(out.reading),
                           "figures_used": out.figures_used,
                           "reasoning": out.reasoning},
                   goto="check")


def _check(state: InsightState) -> Command:
    """Check node: every figure the reader used is in the bundle, and the reading uses
    no internal names."""
    claimed = " ".join(f"{f.value:g}" for f in state.get("figures_used", []))
    invented = output_checks.invented_numerals(claimed, state["sources"])
    if invented:
        reason = (f"figures_used lists values that are not in FIGURES: {', '.join(invented)}. "
                  "List only values that appear in FIGURES, exactly as given, and state no "
                  "other number in the reading.")
        return _retry_or_stop(state, feedback=reason, reasoning=reason)
    typed = [state["experience"], *(c.get("name") for c in
                                    state.get("extra", {}).get("channels") or [])]
    names = output_checks.internal_names(state.get("reading"), typed)
    if names:
        reason = (f"The reading uses field names the operator does not know: "
                  f"{', '.join(names)}. Say what each one means in plain words.")
        return _retry_or_stop(state, feedback=reason, reasoning=reason)
    third = output_checks.third_person(state.get("reading"))
    if third:
        reason = (f"The reading calls the reader {', '.join(third)}. Write to her as "
                  f"\"you\" and \"your\".")
        return _retry_or_stop(state, feedback=reason, reasoning=reason)
    return Command(goto="ground")


def grounder_input(sources: list[Any], narrative: str | None) -> str:
    """The grounder's input."""
    return json.dumps({"SOURCE_VALUES": sources, "NARRATIVE": narrative},
                      indent=2, default=str)


def _ground(state: InsightState) -> Command:
    """Grounder node: judge the narrative against the bundle."""
    user = grounder_input(state["sources"], state.get("reading"))

    try:
        out: Verdict = client.invoke(
            "grounder", Verdict,
            [("system", prompts.prompt("grounder")), ("human", user)],
            ref_id=state.get("run_id"))
    except (API_ERRORS + PARSE_ERRORS) as e:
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

# Three nodes per attempt plus a margin.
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


def build(plan: dict, run_id: str | None = None, budget: RetryBudget | None = None,
          on_progress: Callable[[int, int], None] | None = None) -> list[dict]:
    """One insight per bundle, run in parallel. Ungrounded ones are dropped.
    on_progress gets (finished, total) as each insight finishes."""
    from workflows.insight_bundles import jobs_for

    states: list[InsightState] = [
        {"experience_id": e["id"], "experience": e["title"], "metric": metric,
         "figures": figures, "extra": extra, "sources": sources,
         "attempt": 0, "feedback": None, "error": None, "grounded": False,
         "run_id": run_id, "budget": budget}
        for e, metric, figures, extra, sources in jobs_for(plan)
    ]
    finished, lock = 0, threading.Lock()

    def run(state: InsightState) -> dict:
        nonlocal finished
        out = _run_one(state)
        if on_progress:
            with lock:
                finished += 1
                on_progress(finished, len(states))
        return out

    with ThreadPoolExecutor(max_workers=8) as pool:
        return list(pool.map(run, states))


def quality(insights: list[dict], budget: RetryBudget | None = None) -> dict:
    """Grounded share, retries used, and whether the run is degraded."""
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
