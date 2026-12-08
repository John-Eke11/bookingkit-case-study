"""Start a plan run, poll it, and read or delete saved plans."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel

import actions
from api import experiences, goals
from core import config, db
from core.errors import GuardrailRejection, StalePlan
from metrics import sales
from rules import candidates
from storage import plan_runs
from workflows import insights, recommend

router = APIRouter(prefix="/api", tags=["plan"])


class GeneratePlan(BaseModel):
    year: int
    month: int


def _generate(run_id: str, year: int, month: int) -> None:
    """Generate the plan in the background."""
    try:
        plan_runs.progress(run_id, "rules")
        plan = candidates.build(year, month)
        budget = insights.RetryBudget(config.MAX_RETRIES_PER_PLAN)
        ins = insights.build(
            plan, run_id=run_id, budget=budget,
            on_progress=lambda done, total: plan_runs.progress(run_id, "insights", done, total))
        plan_runs.progress(run_id, "planning")
        result = recommend.run(plan, ins, run_id=run_id)
        plan_runs.progress(run_id, "saving")
        plan_runs.finish(run_id, plan, ins, result, insights.quality(ins, budget))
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

    state = _month(year, month)
    if state["plan_id"]:
        raise HTTPException(409, {
            "error": "plan_exists", "plan_id": state["plan_id"],
            "detail": f"you already have a plan for {year}-{month:02d}; open it, or delete it "
                      f"to make a new one"})
    if state["without_goal"]:
        names = ", ".join(e["title"] for e in state["without_goal"])
        raise HTTPException(409, {
            "error": "goals_missing", "experiences": state["without_goal"],
            "detail": f"set a goal for {names} for {year}-{month:02d} first"})

    run = plan_runs.start(year, month)
    if not run["already_running"]:
        background.add_task(_generate, str(run["id"]), year, month)

    return {"run_id": run["id"], "status": run["status"],
            "already_running": run["already_running"],
            "target_month": run["target_month"], "baseline_month": run["baseline_month"]}


def _month(year: int, month: int) -> dict:
    """Whether a month already has a plan, and which experiences still need a goal."""
    existing = db.query_one(
        """select id from spreeblick.plans
            where vendor_id = %(vendor)s::uuid and target_month = %(mo)s::date
            order by created_at desc limit 1""",
        {**db.VENDOR, "mo": db.month_start(year, month)})
    return {"plan_id": str(existing["id"]) if existing else None,
            "without_goal": goals.without_goal(year, month)}


@router.get("/plan-months")
def plan_months() -> dict:
    """Each month that can be planned, and whether a new plan can be made for it."""
    out = []
    for m in config.MONTHS:
        state = _month(config.YEARS[-1], m)
        blocked = ("plan_exists" if state["plan_id"]
                   else "goals_missing" if state["without_goal"] else None)
        out.append({"period": f"{config.YEARS[-1]}-{m:02d}", "year": config.YEARS[-1],
                    "month": m, **state, "can_start": blocked is None,
                    "blocked_by": blocked})
    return {"months": out}


@router.get("/plan-run")
def plan_run(run_id: str = Query(...)) -> dict:
    plan_runs.sweep_stale()
    row = db.query_one(
        """select id, status, target_month, baseline_month, plan_id, review_status,
                  review_problems, dropped, error, quality, versions, progress,
                  started_at, finished_at
             from spreeblick.plan_runs where id = %(id)s::uuid""",
        {"id": run_id},
    )
    if not row:
        raise HTTPException(404, {"error": "run_not_found"})
    return row


# Per-slot figures from the baseline month, for the analysis charts.
SLOT_FIELDS = ("weekday", "slot_time", "departures", "capacity_seats", "seats_sold",
               "fill_rate", "peer_mean_fill_rate_within_experience", "commissioned_share",
               "days_to_sellout", "n_bookings", "net_revenue", "revpas", "compared")


def _experience(by_exp: dict, experience_id: str, title: str) -> dict:
    return by_exp.setdefault(title, {"experience_id": experience_id, "title": title,
                                     "items": [], "insights": [], "slots": []})


def _chart_data(base_year: int, month: int, target_year: int) -> tuple[list[dict], dict]:
    """Baseline slot metrics, each marked with whether the planned month runs it too,
    and each experience's standing channels."""
    planned = {(str(r["experience_id"]), r["weekday"], r["slot_time"]) for r in db.query(
        """select distinct experience_id, weekday, slot_time from spreeblick.history
            where extract(year from local_date) = %(y)s
              and extract(month from local_date) = %(m)s""",
        {"y": target_year, "m": month})}
    slots = sales.slot_metrics(base_year, month)
    for s in slots:
        s["compared"] = (str(s["experience_id"]), s["weekday"], s["slot_time"]) in planned
    channels = {str(e["experience_id"]): e["channels"]
                for e in sales.experience_metrics(base_year, month)}
    return slots, channels


@router.get("/plans")
def plans() -> dict:
    """Every saved plan, newest first, with how far the operator has got with it."""
    rows = db.query(
        """select p.id as plan_id, p.target_month, p.baseline_month, p.created_at,
                  r.review_status, r.quality,
                  jsonb_array_length(coalesce(r.dropped, '[]'::jsonb)) as dropped,
                  count(pi.id)::int as items,
                  count(pi.id) filter (where pi.decision = 'pending')::int  as pending,
                  count(pi.id) filter (where pi.decision = 'approved')::int as approved,
                  count(pi.id) filter (where pi.decision = 'edited')::int   as edited,
                  count(pi.id) filter (where pi.decision = 'rejected')::int as rejected,
                  count(pi.id) filter (where exists (
                      select 1 from spreeblick.audit_log al
                       where al.plan_item_id = pi.id and al.action <> 'revert'
                         and al.reverted_at is null))::int                   as applied
             from spreeblick.plans p
             left join spreeblick.plan_runs r on r.plan_id = p.id
             left join spreeblick.plan_items pi on pi.plan_id = p.id
            where p.vendor_id = %(vendor)s::uuid
            group by p.id, r.review_status, r.quality, r.dropped
            order by p.created_at desc""",
        db.VENDOR,
    )
    return {"plans": rows}


@router.delete("/plans/{plan_id}")
def delete_plan(plan_id: str) -> dict:
    """Undo the plan's applied changes, then erase the plan, its run, and its audit log
    entries."""
    with db.advisory_lock("apply_plan", plan_id):
        if not db.query_one("select 1 from spreeblick.plans where id = %(id)s::uuid",
                            {"id": plan_id}):
            raise HTTPException(404, {"error": "plan_not_found"})

        live = db.query(
            """select al.id from spreeblick.audit_log al
                 join spreeblick.plan_items pi on pi.id = al.plan_item_id
                where pi.plan_id = %(id)s::uuid and al.action <> 'revert'
                  and al.reverted_at is null""", {"id": plan_id})
        undone, failed = 0, []
        for row in live:
            try:
                actions.revert_action(str(row["id"]), "plan deleted")
                undone += 1
            except (GuardrailRejection, StalePlan) as e:
                failed.append({"audit_log_id": str(row["id"]), "reason": e.code,
                               "detail": str(e)})
        if failed:
            raise HTTPException(409, {
                "error": "undo_failed", "undone": undone, "failed": failed,
                "detail": "some applied changes could not be undone, so the plan was kept"})

        with db.transaction() as write:
            params = {"id": plan_id}
            write("""delete from spreeblick.audit_log where plan_item_id in
                       (select id from spreeblick.plan_items where plan_id = %(id)s::uuid)""",
                  params)
            write("delete from spreeblick.plan_runs where plan_id = %(id)s::uuid", params)
            # Items and insights go with the plan.
            write("delete from spreeblick.plans where id = %(id)s::uuid", params)
    return {"plan_id": plan_id, "deleted": True, "undone": undone}


@router.get("/plan")
def plan(plan_id: str = Query(...)) -> dict:
    head = db.query_one(
        """select id, target_month, baseline_month, type, status, created_at, goals
             from spreeblick.plans where id = %(id)s::uuid""",
        {"id": plan_id},
    )
    if not head:
        raise HTTPException(404, {"error": "plan_not_found"})

    items = db.query(
        """select pi.id as plan_item_id, pi.experience_id, e.title, pi.rule_code,
                  pi.action_type, pi.proposed_payload, pi.final_payload, pi.reasoning,
                  pi.decision, pi.reason_code, pi.reason_text,
                  (select coalesce(json_agg(json_build_object(
                            'kind', f.kind, 'reason_code', f.reason_code,
                            'reason_text', f.reason_text, 'payload_before', f.payload_before,
                            'payload_after', f.payload_after, 'at', f.created_at)
                            order by f.created_at), '[]'::json)
                     from spreeblick.feedback f where f.plan_item_id = pi.id) as history,
                  (select max(al.applied_at) from spreeblick.audit_log al
                    where al.plan_item_id = pi.id and al.action <> 'revert'
                      and al.reverted_at is null) as applied_at
             from spreeblick.plan_items pi
             join spreeblick.experiences e on e.id = pi.experience_id
            where pi.plan_id = %(id)s::uuid
            order by e.title, pi.rule_code""",
        {"id": plan_id},
    )
    insights_rows = db.query(
        """select pin.id as plan_insight_id, pin.thumbs,
                  (select json_build_object('reason_code', f.reason_code,
                                            'reason_text', f.reason_text)
                     from spreeblick.feedback f
                    where f.plan_insight_id = pin.id and f.kind = 'thumbs_down'
                    order by f.created_at desc limit 1) as thumbs_down_reason,
                  pin.experience_id, e.title, pin.metric,
                  pin.values->>'_metric' as insight_metric, pin.values, pin.narrative,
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

    base_year, base_month = (int(x) for x in str(head["baseline_month"])[:7].split("-"))
    target_year = int(str(head["target_month"])[:4])
    slots, channels = _chart_data(base_year, base_month, target_year)

    by_exp: dict = {}
    for key, rows in (("items", items), ("insights", insights_rows)):
        for i in rows:
            _experience(by_exp, i["experience_id"], i["title"])[key].append(i)
    for s in slots:
        _experience(by_exp, s["experience_id"], s["experience"])["slots"].append(
            {k: s[k] for k in SLOT_FIELDS})
    price_lists = experiences.prices()
    goal_by_exp = {g["experience_id"]: {k: v for k, v in g.items()
                                        if k not in ("experience_id", "experience")}
                   for g in head.pop("goals") or []}
    for e in by_exp.values():
        e["channels"] = channels.get(str(e["experience_id"]), [])
        e["prices"] = price_lists.get(str(e["experience_id"]), {})
        e["goal"] = goal_by_exp.get(str(e["experience_id"]))

    return {**head,
            "review": {"status": run.get("review_status"),
                       "problems": run.get("review_problems") or []},
            "dropped": run.get("dropped") or [],
            "quality": run.get("quality") or {},
            "by_experience": sorted(by_exp.values(), key=lambda x: x["title"])}
