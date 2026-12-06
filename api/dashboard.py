"""Per-experience metrics for one month, with the goal and progress against it."""
from fastapi import APIRouter, Query

from core import db
from metrics import sales

router = APIRouter(prefix="/api", tags=["dashboard"])


@router.get("/dashboard")
def dashboard(year: int = Query(...), month: int = Query(...)) -> dict:
    y, m = db.assert_in_range(year, month)

    experiences = sales.experience_metrics(y, m)
    goals = {
        g["experience_id"]: g
        for g in db.query(
            """select experience_id, target_revpas, source, confirmed_at
                 from spreeblick.goals where month = %(mo)s::date""",
            {"mo": db.month_start(y, m)},
        )
    }

    out = []
    for e in experiences:
        g = goals.get(e["experience_id"])
        target = float(g["target_revpas"]) if g else None
        revpas = float(e["revpas"] or 0)
        out.append({
            "experience_id": e["experience_id"],
            "title": e["experience"],
            "capacity_seats": e["capacity_seats"],
            "seats_sold": e["seats_sold"],
            "fill_rate": e["fill_rate"],
            "gross_revenue": e["gross_revenue"],
            "net_revenue": e["net_revenue"],
            "revpas": e["revpas"],
            "goal": None if g is None else {
                "target_revpas": target,
                "source": g["source"],
                "confirmed_at": g["confirmed_at"],
                # An unconfirmed goal is a suggestion, not a commitment.
                "confirmed": g["confirmed_at"] is not None,
            },
            # Null for 2027: no actuals yet, so there is nothing to compare.
            "vs_goal_pct": (
                round((revpas / target - 1) * 100, 2)
                if target and revpas > 0 else None
            ),
        })

    return {"month": db.month_start(y, m), "experiences": out}
