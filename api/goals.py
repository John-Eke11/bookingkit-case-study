"""Read a month's goals, create one, confirm a proposed one."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core import db

router = APIRouter(prefix="/api", tags=["goals"])


def _shape(g: dict) -> dict:
    return {**g, "confirmed": g["confirmed_at"] is not None}


@router.get("/goals")
def read_goals(year: int = Query(...), month: int = Query(...)) -> dict:
    y, m = db.assert_in_range(year, month)
    rows = db.query(
        """select g.id, g.experience_id, e.title, g.month, g.target_revpas,
                  g.source, g.confirmed_at
             from spreeblick.goals g
             join spreeblick.experiences e on e.id = g.experience_id
            where g.month = %(mo)s::date
            order by e.title""",
        {"mo": db.month_start(y, m)},
    )
    return {"month": db.month_start(y, m), "goals": [_shape(g) for g in rows]}


class CreateGoal(BaseModel):
    experience_id: str
    year: int
    month: int
    target_revpas: float = Field(gt=0)


@router.post("/goals")
def create_goal(body: CreateGoal) -> dict:
    y, m = db.assert_in_range(body.year, body.month)

    # A goal needs a baseline month with actuals, so only 2027 is plannable.
    if y != 2027:
        raise HTTPException(400, {
            "error": "goal_month_not_plannable",
            "detail": f"goals are created for 2027 only; {y} has no later year to plan",
        })
    baseline = db.query_one(
        """select count(*)::int as n from spreeblick.history
            where extract(year from local_date) = 2026
              and extract(month from local_date) = %(m)s
              and experience_id = %(e)s::uuid""",
        {"m": m, "e": body.experience_id},
    )
    if not baseline or baseline["n"] == 0:
        raise HTTPException(400, {
            "error": "no_baseline_actuals",
            "detail": f"no 2026 departures for that experience in month {m}",
        })

    rows = db.execute(
        """insert into spreeblick.goals (experience_id, month, target_revpas, source)
           values (%(e)s::uuid, %(mo)s::date, %(t)s, 'operator_set')
           returning id, experience_id, month, target_revpas, source, confirmed_at""",
        {"e": body.experience_id, "mo": db.month_start(y, m), "t": body.target_revpas},
    )
    return {"created": True, "goal": _shape(rows[0])}


class ConfirmGoal(BaseModel):
    goal_id: str


@router.post("/goals/confirm")
def confirm_goal(body: ConfirmGoal) -> dict:
    # target_revpas is kept: the gap between proposed and accepted is worth storing.
    rows = db.execute(
        """update spreeblick.goals
              set confirmed_at = now(), source = 'operator_set'
            where id = %(id)s::uuid and confirmed_at is null
           returning id, experience_id, month, target_revpas, source, confirmed_at""",
        {"id": body.goal_id},
    )
    if not rows:
        raise HTTPException(409, {"error": "goal_not_found_or_already_confirmed"})
    return {"confirmed": True, "goal": _shape(rows[0])}
