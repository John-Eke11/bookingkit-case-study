"""Operating metrics from what the service already records. Read-only."""
from __future__ import annotations

from fastapi import APIRouter, Query

from core import config, db

router = APIRouter(prefix="/api/ops", tags=["ops"])


@router.get("/metrics")
def metrics(days: int = Query(7, ge=1, le=90)) -> dict:
    """Runs, their quality, and model calls by role over the last `days` days."""
    window = {"d": days, **db.VENDOR}
    runs = db.query(
        """select status, review_status, count(*) as runs,
                  count(*) filter (where (quality->>'degraded')::boolean) as degraded,
                  round(avg((quality->>'grounded_share')::numeric), 3) as avg_grounded_share,
                  round(avg(extract(epoch from finished_at - started_at))::numeric, 1)
                    as avg_seconds
             from spreeblick.plan_runs
            where vendor_id = %(vendor)s::uuid
              and started_at > now() - make_interval(days => %(d)s)
            group by status, review_status order by status, review_status""",
        window)
    calls = db.query(
        """select role, model_id, count(*) as calls,
                  count(error) as errors,
                  round(count(error)::numeric / count(*), 3) as error_rate,
                  percentile_cont(0.5) within group (order by latency_ms) as p50_ms,
                  percentile_cont(0.95) within group (order by latency_ms) as p95_ms,
                  sum(input_tokens) as input_tokens, sum(output_tokens) as output_tokens
             from spreeblick.model_calls
            where not cached and created_at > now() - make_interval(days => %(d)s)
            group by role, model_id order by role""",
        window)
    errors = db.query(
        """select error, role, count(*) as calls, max(created_at) as last_seen
             from spreeblick.model_calls
            where error is not null and created_at > now() - make_interval(days => %(d)s)
            group by error, role order by calls desc""",
        window)
    today = db.query_one(
        """select count(*) as n from spreeblick.plan_runs
            where vendor_id = %(vendor)s::uuid and started_at > now() - interval '24 hours'""",
        db.VENDOR)
    return {"days": days, "runs": runs, "model_calls": calls, "errors": errors,
            "daily_cap": {"used": today["n"], "limit": config.MAX_PLAN_RUNS_PER_DAY},
            "thresholds": {"min_grounded_share": config.MIN_GROUNDED_SHARE,
                           "retry_budget_per_run": config.MAX_RETRIES_PER_PLAN}}
