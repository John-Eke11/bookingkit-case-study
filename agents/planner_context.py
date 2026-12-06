"""The planner's context: everything it may cite, and nothing it may not.

Deterministic. The plan/check/review graph is in agents/recommend_workflow.py.
"""
from __future__ import annotations

from core import db
from guardrails import output_checks
from rules import season


def _scope(c: dict) -> str:
    """A rolled-up finding carries no weekday; a slot-level one does."""
    if c.get("level") == "experience" or c.get("weekday") in (None, "*"):
        n, total = c.get("slots_firing"), c.get("slots_total")
        return f"experience ({n} of {total} slots)" if n else "experience (whole month)"
    return f"{c['weekday']} {c['slot_time']}"


def context_for(plan: dict, insights: list[dict]) -> dict:
    target = plan["target"]
    goals = db.query(
        """select g.experience_id, e.title, g.target_revpas, g.source, g.confirmed_at
             from spreeblick.goals g join spreeblick.experiences e on e.id = g.experience_id
            where g.month = %(mo)s::date""",
        {"mo": db.month_start(target["year"], target["month"])},
    )
    bands = {e["title"]: (season.baseline_for(e["id"], target["month"]) or {}).get("band")
             for e in plan["experiences"]}

    return {
        "CANDIDATES": [{
            "candidate_id": c["candidate_id"], "rule": c["rule_code"],
            "experience_id": c["experience_id"], "experience": c["experience"],
            "scope": _scope(c),
            "action_type": c["action_type"], "payload": c["payload"],
            "evidence": c["evidence"],
            "droppable": c["rule_code"] not in output_checks.NON_DISCRETIONARY,
        } for c in plan["candidates"]],
        "INSIGHTS": [{"experience": i["experience"], "metric": i["metric"],
                      "reading": i["reading"]} for i in insights if i["grounded"]],
        "GOALS": [{"experience": g["title"], "target_revpas": float(g["target_revpas"]),
                   "source": g["source"],
                   "confirmed": g["confirmed_at"] is not None} for g in goals],
        "SEASON": bands,
        "PLANNED_CONFIG": {e["title"]: season.current_kind(
            e["id"], target["year"], target["month"]) for e in plan["experiences"]},
        "GUARDRAIL_REJECTIONS": plan["guardrail_rejections"],
    }
