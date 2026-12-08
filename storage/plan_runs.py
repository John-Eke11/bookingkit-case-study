"""Plan run lifecycle and saving a finished plan."""
from __future__ import annotations

import psycopg

from actions.registry import ACTIONS
from core import config, db
from core.errors import RateLimited
from llm import prompts
from metrics import sales
from rules import candidates, season

# Insight metric to plan_insights.metric.
METRIC_COLUMN = {
    "fill_vs_peer": "fill",
    "sellout_lead": "lead_time",
    "commissioned_share": "channel_mix",
    "channel_exposure": "channel_mix",
}

def _grounding_status(insight: dict) -> str:
    if not insight.get("grounded"):
        return "templated"
    return "retried" if insight.get("attempts", 1) > 1 else "passed"


def sweep_stale() -> int:
    """Fail runs that stopped without finishing."""
    rows = db.execute(
        """update spreeblick.plan_runs
              set status = 'failed', finished_at = now(),
                  error = coalesce(error, 'the worker ended without finishing')
            where status = 'generating'
              and started_at < now() - make_interval(mins => %(m)s)
           returning id""",
        {"m": config.PLAN_RUN_STALE_MINUTES},
    )
    return len(rows)


def start(target_year: int, target_month: int) -> dict:
    """Start a run for the month, or return the one already running."""
    sweep_stale()
    base_year, month = db.baseline_for(target_year, target_month)
    params = {**db.VENDOR,
              "t": db.month_start(target_year, target_month),
              "b": db.month_start(base_year, month)}
    with db.advisory_lock("plan_runs", config.VENDOR_ID):
        running = _in_flight(params)
        if running:
            return {**running, "already_running": True}
        _check_daily_cap()
        try:
            row = db.execute(
                """insert into spreeblick.plan_runs
                     (vendor_id, target_month, baseline_month, versions)
                   values (%(vendor)s::uuid, %(t)s::date, %(b)s::date, %(v)s::jsonb)
                   returning id, status, target_month, baseline_month, started_at""",
                {**params, "v": db.json_dumps(prompts.versions())},
            )[0]
            return {**row, "already_running": False}
        except psycopg.errors.UniqueViolation:
            return {**_in_flight(params), "already_running": True}


def _in_flight(params: dict) -> dict | None:
    return db.query_one(
        """select id, status, target_month, baseline_month, started_at
             from spreeblick.plan_runs
            where vendor_id = %(vendor)s::uuid and target_month = %(t)s::date
              and status = 'generating'""",
        params,
    )


def _check_daily_cap() -> None:
    row = db.query_one(
        """select count(*) as n,
                  extract(epoch from min(started_at) + interval '24 hours' - now())::int
                    as retry_after
             from spreeblick.plan_runs
            where vendor_id = %(vendor)s::uuid and started_at > now() - interval '24 hours'""",
        db.VENDOR,
    )
    if row["n"] >= config.MAX_PLAN_RUNS_PER_DAY:
        raise RateLimited(config.MAX_PLAN_RUNS_PER_DAY,
                          max(60, row["retry_after"] or 24 * 3600))


def progress(run_id: str, stage: str, done: int | None = None,
             total: int | None = None) -> None:
    """Record how far a run has got. Never raises."""
    try:
        db.execute(
            """update spreeblick.plan_runs set progress = %(p)s::jsonb
                where id = %(id)s::uuid and status = 'generating'""",
            {"id": run_id, "p": db.json_dumps({"stage": stage, "done": done, "total": total})},
        )
    except Exception as e:  # noqa: BLE001
        print(f"[plan_runs] progress update dropped: {e}")


def fail(run_id: str, error: str) -> None:
    db.execute(
        """update spreeblick.plan_runs
              set status = 'failed', finished_at = now(), error = %(e)s
            where id = %(id)s::uuid and status = 'generating'""",
        {"id": run_id, "e": error[:2000]},
    )


def _expected_before(candidate: dict, target_year: int, target_month: int) -> dict:
    """The configuration the item was planned against."""
    eid = candidate["experience_id"]
    if candidate["action_type"] == "assign_price_list":
        return {"price_lists": season.price_lists(eid, target_year, target_month),
                "prices": season.adult_prices(eid)}
    return {"allocations": db.query(
        """select c.name, ca.quota_seats from spreeblick.channel_allocations ca
             join spreeblick.channels c on c.id = ca.channel_id
            where ca.experience_id = %(e)s::uuid and ca.date_id is null
            order by c.name""",
        {"e": eid})}


def _slots(candidate: dict, target_year: int, target_month: int) -> list[dict]:
    """The weekday and time slots an action covers."""
    if candidate.get("level") == "experience" or candidate.get("weekday") in (None, "*"):
        return [{"weekday": s["weekday"], "slot_time": s["slot_time"]}
                for s in candidate.get("slots") or db.query(
                    candidates.SLOT_QUERY,
                    {"e": candidate["experience_id"], "y": target_year, "m": target_month})]
    return [{"weekday": candidate["weekday"], "slot_time": candidate["slot_time"]}]


def _date_ids(candidate: dict, slots: list[dict], target_year: int,
              target_month: int) -> list[str]:
    """The dates an action covers."""
    out: list[str] = []
    for s in slots:
        out += sales.slot_date_ids(target_year, target_month,
                                     candidate["experience_id"], s["weekday"], s["slot_time"])
    return sorted(set(out))


def finish(run_id: str, plan: dict, insights: list[dict], result: dict,
           quality: dict | None = None) -> dict:
    """Save the plan, its insights and items, and close the run."""
    target, base = plan["target"], plan["baseline"]
    by_id = {c["candidate_id"]: c for c in plan["candidates"]}
    selected = [(e, s) for e in result["response"]["by_experience"]
                for s in e.get("selected", [])]
    dropped = [{"candidate_id": d["candidate_id"],
                "rule_code": by_id.get(d["candidate_id"], {}).get("rule_code"),
                "experience_id": e["experience_id"], "why": d["why"]}
               for e in result["response"]["by_experience"] for d in e.get("dropped", [])]

    notes = {str(e["experience_id"]): e.get("goal") or None
             for e in result["response"]["by_experience"]}
    goals = [{**g, "note": notes.get(str(g["experience_id"]))}
             for g in result.get("goals", [])]

    with db.transaction() as write:
        plan_id = write(
            """insert into spreeblick.plans
                 (vendor_id, target_month, baseline_month, type, status, goals)
               values (%(vendor)s::uuid, %(t)s::date, %(b)s::date, 'forward', 'draft',
                       %(g)s::jsonb)
               returning id""",
            {**db.VENDOR, "t": db.month_start(target["year"], target["month"]),
             "b": db.month_start(base["year"], base["month"]), "g": db.json_dumps(goals)},
        )[0]["id"]

        for i in insights:
            write(
                """insert into spreeblick.plan_insights
                     (plan_id, experience_id, metric, values, narrative, grounding_status)
                   values (%(p)s::uuid, %(e)s::uuid, %(m)s, %(v)s::jsonb, %(n)s, %(g)s)""",
                {"p": plan_id, "e": i["experience_id"],
                 "m": METRIC_COLUMN[i["metric"]],
                 "v": db.json_dumps({**i["figures_used"], "_metric": i["metric"]}),
                 "n": i["reading"], "g": _grounding_status(i)},
            )

        for _exp, s in selected:
            cand = by_id.get(s["candidate_id"])
            if cand is None or cand["action_type"] not in ACTIONS:
                continue
            slots = _slots(cand, target["year"], target["month"])
            payload = {
                **cand["payload"],
                "candidate_id": cand["candidate_id"],
                "slots": slots,
                "date_ids": _date_ids(cand, slots, target["year"], target["month"]),
                "expected_before": _expected_before(cand, target["year"], target["month"]),
            }
            write(
                """insert into spreeblick.plan_items
                     (plan_id, experience_id, rule_code, action_type, proposed_payload,
                      reasoning)
                   values (%(p)s::uuid, %(e)s::uuid, %(r)s, %(a)s, %(pay)s::jsonb, %(why)s)""",
                {"p": plan_id, "e": cand["experience_id"], "r": cand["rule_code"],
                 "a": cand["action_type"], "pay": db.json_dumps(payload),
                 "why": s["reasoning"]},
            )

        write(
            """update spreeblick.plan_runs
                  set status = 'done', finished_at = now(), plan_id = %(pid)s::uuid,
                      dropped = %(d)s::jsonb, review_status = %(rs)s,
                      review_problems = %(rp)s::jsonb, quality = %(q)s::jsonb
                where id = %(id)s::uuid""",
            {"id": run_id, "pid": plan_id, "d": db.json_dumps(dropped),
             "rs": result["review_status"], "rp": db.json_dumps(result["review_problems"]),
             "q": db.json_dumps(quality or {})},
        )

    return {"plan_id": plan_id, "items": len(selected), "dropped": len(dropped)}
