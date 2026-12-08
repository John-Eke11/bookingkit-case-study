"""Read a month's goals, and create, edit or delete one. Every goal is the operator's own."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core import db

router = APIRouter(prefix="/api", tags=["goals"])

_RETURNING = "returning id, experience_id, month, target_revpas"


def without_goal(y: int, m: int) -> list[dict]:
    """Active experiences that ran this month last year and have no goal for it yet."""
    return db.query(
        """select e.id as experience_id, e.title
             from spreeblick.experiences e
            where e.vendor_id = %(vendor)s::uuid and e.status = 'active'
              and exists (select 1 from spreeblick.history h
                           where h.experience_id = e.id
                             and extract(year from h.local_date) = %(by)s
                             and extract(month from h.local_date) = %(m)s)
              and not exists (select 1 from spreeblick.goals g
                               where g.experience_id = e.id and g.month = %(mo)s::date)
            order by e.title""",
        {**db.VENDOR, "by": y - 1, "m": m, "mo": db.month_start(y, m)},
    )


@router.get("/goals")
def read_goals(year: int = Query(...), month: int = Query(...)) -> dict:
    y, m = db.assert_in_range(year, month)
    rows = db.query(
        """select g.id, g.experience_id, e.title, g.month, g.target_revpas
             from spreeblick.goals g
             join spreeblick.experiences e on e.id = g.experience_id
            where g.month = %(mo)s::date and e.status = 'active'
            order by e.title""",
        {"mo": db.month_start(y, m)},
    )
    return {"month": db.month_start(y, m), "goals": rows, "without_goal": without_goal(y, m)}


class CreateGoal(BaseModel):
    experience_id: str
    year: int
    month: int
    target_revpas: float = Field(gt=0)


@router.post("/goals")
def create_goal(body: CreateGoal) -> dict:
    y, m = db.assert_in_range(body.year, body.month)

    # Goals only for 2027.
    if y != 2027:
        raise HTTPException(400, {
            "error": "goal_month_not_plannable",
            "detail": f"goals are created for 2027 only; {y} has no later year to plan",
        })
    exp = db.query_one("select status from spreeblick.experiences where id = %(e)s::uuid",
                       {"e": body.experience_id})
    if exp and exp["status"] != "active":
        raise HTTPException(409, {"error": "experience_inactive",
                                  "detail": "reactivate the experience to set a goal for it"})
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
        f"""insert into spreeblick.goals
              (experience_id, month, target_revpas)
            values (%(e)s::uuid, %(mo)s::date, %(t)s)
            on conflict (experience_id, month) do nothing
            {_RETURNING}""",
        {"e": body.experience_id, "mo": db.month_start(y, m), "t": body.target_revpas},
    )
    if not rows:
        raise HTTPException(409, {
            "error": "goal_exists",
            "detail": "that experience already has a goal for this month; edit it instead",
        })
    return {"created": True, "goal": rows[0]}


class EditGoal(BaseModel):
    target_revpas: float = Field(gt=0)


@router.patch("/goals/{goal_id}")
def edit_goal(goal_id: str, body: EditGoal) -> dict:
    rows = db.execute(
        f"""update spreeblick.goals set target_revpas = %(t)s
             where id = %(id)s::uuid {_RETURNING}""",
        {"id": goal_id, "t": body.target_revpas},
    )
    if not rows:
        raise HTTPException(404, {"error": "goal_not_found"})
    return {"updated": True, "goal": rows[0]}


@router.delete("/goals/{goal_id}")
def delete_goal(goal_id: str) -> dict:
    rows = db.execute("delete from spreeblick.goals where id = %(id)s::uuid returning id",
                      {"id": goal_id})
    if not rows:
        raise HTTPException(404, {"error": "goal_not_found"})
    return {"deleted": True, "goal_id": goal_id}
