"""Select among pre-validated candidates, then check the selection before anyone sees it."""
from __future__ import annotations

import json
import pathlib

import bedrock
import config
import db
from engine import review, season

PROMPTS = pathlib.Path(__file__).parent.parent / "prompts"

PLANNER_SCHEMA = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "by_experience": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "experience_id": {"type": "string"},
                "summary": {"type": "string"},
                "selected": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"candidate_id": {"type": "string"},
                                   "reasoning": {"type": "string"}},
                    "required": ["candidate_id", "reasoning"]}},
                "dropped": {"type": "array", "items": {
                    "type": "object",
                    "properties": {"candidate_id": {"type": "string"},
                                   "why": {"type": "string"}},
                    "required": ["candidate_id", "why"]}},
            },
            "required": ["experience_id", "summary", "selected", "dropped"]}},
    },
    "required": ["reasoning", "by_experience"],
}

REVIEWER_SCHEMA = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "pass": {"type": "boolean"},
        "problems": {"type": "array", "items": {
            "type": "object",
            "properties": {"plan_item_id": {"type": "string"}, "kind": {"type": "string"},
                           "what": {"type": "string"}, "fix": {"type": "string"}},
            "required": ["plan_item_id", "kind", "what", "fix"]}},
    },
    "required": ["reasoning", "pass", "problems"],
}


def _scope(c: dict) -> str:
    """A rolled-up finding carries no weekday; a slot-level one does."""
    if c.get("level") == "experience" or c.get("weekday") in (None, "*"):
        n, total = c.get("slots_firing"), c.get("slots_total")
        return f"experience ({n} of {total} slots)" if n else "experience (whole month)"
    return f"{c['weekday']} {c['slot_time']}"


def _context(plan: dict, insights: list[dict]) -> dict:
    target = plan["target"]
    goals = db.query(
        """select g.experience_id, e.title, g.target_revpas, g.source, g.confirmed_at
             from spreeblick.goals g join spreeblick.experiences e on e.id = g.experience_id
            where g.month = %(mo)s::date""",
        {"mo": db.month_start(target["year"], target["month"])},
    )
    notes = db.query(
        """select coalesce(e.title, 'ACCOUNT') as scope, n.period_start, n.body
             from spreeblick.notes n
             left join spreeblick.experiences e on e.id = n.experience_id
            order by n.period_start""",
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
        } for c in plan["candidates"]],
        "INSIGHTS": [{"experience": i["experience"], "metric": i["metric"],
                      "reading": i["reading"]} for i in insights if i["grounded"]],
        "GOALS": [{"experience": g["title"], "target_revpas": float(g["target_revpas"]),
                   "source": g["source"],
                   "confirmed": g["confirmed_at"] is not None} for g in goals],
        "SEASON": bands,
        "NOTES": [{"scope": n["scope"], "period": str(n["period_start"]),
                   "body": n["body"]} for n in notes],
        "PLANNED_CONFIG": {e["title"]: season.current_kind(
            e["id"], target["year"], target["month"]) for e in plan["experiences"]},
        "GUARDRAIL_REJECTIONS": plan["guardrail_rejections"],
    }


def _call_planner(ctx: dict, feedback: list[dict] | None, run_id: str | None) -> dict:
    system = (PROMPTS / "planner.md").read_text()
    user = json.dumps(ctx, indent=2, default=str)
    if feedback:
        user += ("\n\nYour previous response was rejected on review. Fix these specific "
                 "problems and reissue the whole plan:\n" + json.dumps(feedback, indent=2))
    return bedrock.converse("planner", system, user, PLANNER_SCHEMA,
                            max_tokens=4000, workflow="plan", ref_id=run_id)


def _call_reviewer(ctx: dict, response: dict, run_id: str | None) -> dict:
    system = (PROMPTS / "reviewer.md").read_text()
    user = json.dumps({"CANDIDATES": ctx["CANDIDATES"], "INSIGHTS": ctx["INSIGHTS"],
                       "GOALS": ctx["GOALS"], "NOTES": ctx["NOTES"],
                       "SEASON": ctx["SEASON"], "PLAN": response},
                      indent=2, default=str)
    return bedrock.converse("reviewer", system, user, REVIEWER_SCHEMA,
                            max_tokens=4000, workflow="plan", ref_id=run_id)


def run(plan: dict, insights: list[dict], run_id: str | None = None) -> dict:
    """Plan, then review. Deterministic checks first; the model reviews only what survives."""
    ctx = _context(plan, insights)
    feedback, response, review_status, problems = None, None, "skipped", []

    for round_no in range(config.MAX_REVIEW_ROUNDS + 1):
        response = _call_planner(ctx, feedback, run_id)["data"]

        # Free, reproducible, and the one failure a model will not reliably notice.
        det = review.check(plan["candidates"], response, insights)
        if not det["ok"]:
            feedback = det["problems"]
            review_status, problems = "unresolved", det["problems"]
            continue

        try:
            verdict = _call_reviewer(ctx, response, run_id)["data"]
        except Exception as e:  # noqa: BLE001
            review_status, problems = "skipped", [{"kind": "reviewer_error",
                                                   "what": str(e)[:200]}]
            break

        if verdict["pass"]:
            review_status, problems = "passed", []
            break
        feedback, problems = verdict["problems"], verdict["problems"]
        review_status = "unresolved"

    return {"response": response, "review_status": review_status,
            "review_problems": problems, "context": ctx}
