"""plan_runs lifecycle and the write of a finished plan."""
from __future__ import annotations

import psycopg

from core import config, db
from core.errors import RateLimited
from metrics import sales

# plan_items.action_type is constrained to these three; add_exposure is not legal.
LEGAL_ACTIONS = {"assign_price_list", "move_time", "set_quota"}

# plan_insights.metric is a closed set of four. Our rule-facing names are more specific,
# so they map on write; both channel questions land on channel_mix. `revpas` is in the
# schema but no rule reads it.
METRIC_COLUMN = {
    "fill_vs_peer": "fill",
    "sellout_lead": "lead_time",
    "commissioned_share": "channel_mix",
    "channel_exposure": "channel_mix",
}

# grounding_status allows passed | retried | templated -- not 'fallback'.
def _grounding_status(insight: dict) -> str:
    if not insight.get("grounded"):
        return "templated"
    return "retried" if insight.get("attempts", 1) > 1 else "passed"


def sweep_stale() -> int:
    """Fail runs whose worker died. A status nothing can close blocks its month forever."""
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
    """Claim the month, or return the run already holding it.

    Joining a run in flight is free, so only a new run counts against the daily cap. The
    partial unique index is the invariant for one run per month; the lock serialises the
    count with the insert.
    """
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
                {**params, "v": db.json_dumps(_versions())},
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


def _versions() -> dict:
    from agents import models
    return models.versions()


def fail(run_id: str, error: str) -> None:
    db.execute(
        """update spreeblick.plan_runs
              set status = 'failed', finished_at = now(), error = %(e)s
            where id = %(id)s::uuid and status = 'generating'""",
        {"id": run_id, "e": error[:2000]},
    )


def _expected_before(candidate: dict, target_year: int, target_month: int) -> dict:
    """The configuration this item was generated against (§6.3's staleness check)."""
    eid = candidate["experience_id"]
    if candidate["action_type"] == "assign_price_list":
        rows = db.query(
            """select distinct price_list from spreeblick.history
                where experience_id = %(e)s::uuid
                  and extract(year from local_date) = %(y)s
                  and extract(month from local_date) = %(m)s""",
            {"e": eid, "y": target_year, "m": target_month},
        )
        return {"price_lists": sorted(r["price_list"] for r in rows)}
    return {"allocations": db.query(
        """select c.name, ca.quota_seats from spreeblick.channel_allocations ca
             join spreeblick.channels c on c.id = ca.channel_id
            where ca.experience_id = %(e)s::uuid and ca.date_id is null
            order by c.name""",
        {"e": eid})}


def _date_ids(candidate: dict, target_year: int, target_month: int) -> list[str]:
    """A slot action expands to its matching dates; an experience action to all of them."""
    if candidate.get("level") == "experience" or candidate.get("weekday") in (None, "*"):
        slots = candidate.get("slots") or db.query(
            """select distinct weekday, slot_time from spreeblick.history
                where experience_id = %(e)s::uuid
                  and extract(year from local_date) = %(y)s
                  and extract(month from local_date) = %(m)s""",
            {"e": candidate["experience_id"], "y": target_year, "m": target_month})
    else:
        slots = [{"weekday": candidate["weekday"], "slot_time": candidate["slot_time"]}]

    out: list[str] = []
    for s in slots:
        out += sales.slot_date_ids(target_year, target_month,
                                     candidate["experience_id"], s["weekday"], s["slot_time"])
    return sorted(set(out))


def finish(run_id: str, plan: dict, insights: list[dict], result: dict,
           quality: dict | None = None) -> dict:
    """Write plans, plan_insights and plan_items, then close the run. One transaction."""
    target, base = plan["target"], plan["baseline"]
    by_id = {c["candidate_id"]: c for c in plan["candidates"]}
    selected = [(e, s) for e in result["response"]["by_experience"]
                for s in e.get("selected", [])]
    dropped = [{"candidate_id": d["candidate_id"],
                "rule_code": by_id.get(d["candidate_id"], {}).get("rule_code"),
                "experience_id": e["experience_id"], "why": d["why"]}
               for e in result["response"]["by_experience"] for d in e.get("dropped", [])]

    with db.transaction() as write:
        plan_id = write(
            """insert into spreeblick.plans
                 (vendor_id, target_month, baseline_month, type, status)
               values (%(vendor)s::uuid, %(t)s::date, %(b)s::date, 'forward', 'draft')
               returning id""",
            {**db.VENDOR, "t": db.month_start(target["year"], target["month"]),
             "b": db.month_start(base["year"], base["month"])},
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
            if cand is None or cand["action_type"] not in LEGAL_ACTIONS:
                continue
            payload = {
                **cand["payload"],
                "candidate_id": cand["candidate_id"],
                "date_ids": _date_ids(cand, target["year"], target["month"]),
                # §6.3 reads this back inside the apply transaction.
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
