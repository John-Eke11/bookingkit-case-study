"""The planner's input: everything it may cite."""
from __future__ import annotations

from core import db
from guardrails import output_checks
from metrics import sales
from rules import season


def _scope(c: dict) -> str:
    """A finding's slot label, or experience-wide."""
    if c.get("level") == "experience" or c.get("weekday") in (None, "*"):
        n, total = c.get("slots_firing"), c.get("slots_total")
        return f"experience ({n} of {total} slots)" if n else "experience (whole month)"
    return f"{c['weekday']} {c['slot_time']}"


def goals_for(year: int, month: int) -> list[dict]:
    """Each active experience's goal for the month, beside what it made the year before."""
    rows = db.query(
        """select g.experience_id, e.title, g.target_revpas
             from spreeblick.goals g join spreeblick.experiences e on e.id = g.experience_id
            where g.month = %(mo)s::date and e.status = 'active'
            order by e.title""",
        {"mo": db.month_start(year, month)},
    )
    before = {str(e["experience_id"]): e["revpas"]
              for e in sales.experience_metrics(year - 1, month)}
    out = []
    for g in rows:
        target, last = float(g["target_revpas"]), before.get(str(g["experience_id"]))
        last = round(float(last), 2) if last is not None else None
        out.append({
            "experience_id": str(g["experience_id"]), "experience": g["title"],
            "goal_revenue_per_seat": target,
            "last_year_revenue_per_seat": last,
            "change_needed_pct": round((target / last - 1) * 100) if last else None,
        })
    return out


def context_for(plan: dict, insights: list[dict]) -> dict:
    target = plan["target"]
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
        "GOALS": goals_for(target["year"], target["month"]),
        "SEASON": bands,
        "PLANNED_CONFIG": {e["title"]: season.current_kind(
            e["id"], target["year"], target["month"]) for e in plan["experiences"]},
        "GUARDRAIL_REJECTIONS": plan["guardrail_rejections"],
    }
