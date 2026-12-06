"""generate-plan and the run poll. The pipeline runs in the background, not in the request."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel

from agents import insights_workflow, recommend_workflow
from core import config, db
from rules import candidates
from storage import plan_runs

router = APIRouter(prefix="/api", tags=["plan"])


class GeneratePlan(BaseModel):
    year: int
    month: int


def _generate(run_id: str, year: int, month: int) -> None:
    """Runs after the response is sent. A dead worker is caught by the stale sweep."""
    try:
        plan = candidates.build(year, month)
        budget = insights_workflow.RetryBudget(config.MAX_RETRIES_PER_PLAN)
        ins = insights_workflow.build(plan, run_id=run_id, budget=budget)
        result = recommend_workflow.run(plan, ins, run_id=run_id)
        plan_runs.finish(run_id, plan, ins, result, insights_workflow.quality(ins, budget))
    except Exception as e:  # noqa: BLE001
        plan_runs.fail(run_id, f"{type(e).__name__}: {e}")


@router.post("/generate-plan")
def generate_plan(body: GeneratePlan, background: BackgroundTasks) -> dict:
    year, month = db.assert_in_range(body.year, body.month)
    try:
        db.baseline_for(year, month)
    except Exception:
        raise HTTPException(400, {
            "error": "not_plannable",
            "detail": f"{year}-{month:02d} has no baseline month with actuals; "
                      f"only 2027 can be planned",
        }) from None

    run = plan_runs.start(year, month)
    if not run["already_running"]:
        background.add_task(_generate, str(run["id"]), year, month)

    return {"run_id": run["id"], "status": run["status"],
            "already_running": run["already_running"],
            "target_month": run["target_month"], "baseline_month": run["baseline_month"]}


@router.get("/plan-run")
def plan_run(run_id: str = Query(...)) -> dict:
    plan_runs.sweep_stale()
    row = db.query_one(
        """select id, status, target_month, baseline_month, plan_id, review_status,
                  review_problems, dropped, error, quality, versions, started_at,
                  finished_at
             from spreeblick.plan_runs where id = %(id)s::uuid""",
        {"id": run_id},
    )
    if not row:
        raise HTTPException(404, {"error": "run_not_found"})
    return row


@router.get("/plan")
def plan(plan_id: str = Query(...)) -> dict:
    head = db.query_one(
        """select id, target_month, baseline_month, type, status, created_at
             from spreeblick.plans where id = %(id)s::uuid""",
        {"id": plan_id},
    )
    if not head:
        raise HTTPException(404, {"error": "plan_not_found"})

    items = db.query(
        """select pi.id as plan_item_id, pi.experience_id, e.title, pi.rule_code,
                  pi.action_type, pi.proposed_payload, pi.reasoning, pi.decision,
                  pi.reason_code, pi.reason_text
             from spreeblick.plan_items pi
             join spreeblick.experiences e on e.id = pi.experience_id
            where pi.plan_id = %(id)s::uuid
            order by e.title, pi.rule_code""",
        {"id": plan_id},
    )
    insights_rows = db.query(
        """select pin.experience_id, e.title, pin.metric, pin.values, pin.narrative,
                  pin.grounding_status
             from spreeblick.plan_insights pin
             join spreeblick.experiences e on e.id = pin.experience_id
            where pin.plan_id = %(id)s::uuid
            order by e.title, pin.metric""",
        {"id": plan_id},
    )
    run = db.query_one(
        """select id as run_id, review_status, review_problems, dropped, quality
             from spreeblick.plan_runs where plan_id = %(id)s::uuid""",
        {"id": plan_id},
    ) or {}

    by_exp: dict = {}
    for i in items:
        by_exp.setdefault(i["title"], {"experience_id": i["experience_id"],
                                       "title": i["title"], "items": [], "insights": []})
        by_exp[i["title"]]["items"].append(i)
    for i in insights_rows:
        by_exp.setdefault(i["title"], {"experience_id": i["experience_id"],
                                       "title": i["title"], "items": [], "insights": []})
        by_exp[i["title"]]["insights"].append(i)

    return {**head,
            "review": {"status": run.get("review_status"),
                       "problems": run.get("review_problems") or []},
            "dropped": run.get("dropped") or [],
            "quality": run.get("quality") or {},
            "by_experience": sorted(by_exp.values(), key=lambda x: x["title"])}
