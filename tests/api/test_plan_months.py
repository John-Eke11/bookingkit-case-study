"""One plan per month, made only once every experience has a goal for it."""
import json

import pytest
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)

CITY = "11111111-1111-1111-1111-111111111101"


def _no_plans(q, month: int) -> None:
    """Erase the month's plans inside the test's transaction."""
    params = {"mo": f"2027-{month:02d}-01"}
    q("""delete from spreeblick.audit_log where plan_item_id in
           (select pi.id from spreeblick.plan_items pi join spreeblick.plans p on p.id = pi.plan_id
             where p.target_month = %(mo)s::date)""", params)
    q("""delete from spreeblick.plan_runs where target_month = %(mo)s::date
            or plan_id in (select id from spreeblick.plans where target_month = %(mo)s::date)""",
      params)
    q("delete from spreeblick.plans where target_month = %(mo)s::date", params)


def _month(period: str) -> dict:
    return next(m for m in client.get("/api/plan-months").json()["months"]
                if m["period"] == period)


@pytest.mark.db
def test_a_month_without_every_goal_cant_be_planned(rollback_db):
    _no_plans(rollback_db, 7)
    rollback_db("""insert into spreeblick.goals (experience_id, month, target_revpas)
                   select id, '2027-07-01', 10 from spreeblick.experiences
                    where status = 'active' and id <> %(e)s::uuid
                   on conflict (experience_id, month) do nothing""", {"e": CITY})
    rollback_db("""delete from spreeblick.goals
                    where month = '2027-07-01' and experience_id = %(e)s::uuid""", {"e": CITY})
    july = _month("2027-07")
    assert (july["can_start"], july["blocked_by"]) == (False, "goals_missing")
    assert [e["title"] for e in july["without_goal"]] == ["Spree City Cruise"]

    resp = client.post("/api/generate-plan", json={"year": 2027, "month": 7})
    assert resp.status_code == 409
    body = resp.json()["detail"]
    assert body["error"] == "goals_missing"
    assert body["experiences"][0]["experience_id"] == CITY


@pytest.mark.db
def test_a_month_with_a_plan_cant_be_planned_again(rollback_db):
    _no_plans(rollback_db, 8)
    plan_id = str(rollback_db("""insert into spreeblick.plans (target_month, baseline_month)
                                 values ('2027-08-01', '2026-08-01') returning id""")[0]["id"])
    august = _month("2027-08")
    assert (august["plan_id"], august["blocked_by"], august["can_start"]) == (
        plan_id, "plan_exists", False)

    resp = client.post("/api/generate-plan", json={"year": 2027, "month": 8})
    assert resp.status_code == 409
    assert resp.json()["detail"] == {**resp.json()["detail"], "error": "plan_exists",
                                     "plan_id": plan_id}


@pytest.mark.db
def test_a_plan_shows_the_goals_it_was_made_against(rollback_db):
    goals = [{"experience_id": CITY, "experience": "Spree City Cruise",
              "goal_revenue_per_seat": 13.43, "last_year_revenue_per_seat": 12.55,
              "change_needed_pct": 7, "note": "Your goal is €13.43 per available seat."}]
    plan_id = rollback_db("""insert into spreeblick.plans (target_month, baseline_month, goals)
                             values ('2027-06-01', '2026-06-01', %(g)s::jsonb) returning id""",
                          {"g": json.dumps(goals)})[0]["id"]
    body = client.get("/api/plan", params={"plan_id": str(plan_id)}).json()
    by_title = {e["title"]: e for e in body["by_experience"]}
    assert by_title["Spree City Cruise"]["goal"] == {
        "goal_revenue_per_seat": 13.43, "last_year_revenue_per_seat": 12.55,
        "change_needed_pct": 7, "note": "Your goal is €13.43 per available seat."}
    assert by_title["Sundowner Cruise"]["goal"] is None
    assert "goals" not in body
