"""HTTP status codes, error codes and response fields the frontend reads."""
import uuid

import pytest
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)
NOWHERE = str(uuid.uuid4())


def error_code(resp) -> str:
    body = resp.json()
    detail = body.get("detail")
    if isinstance(detail, list):
        return "invalid_request"
    return (detail if isinstance(detail, dict) else body).get("error", "")


# --- no database needed ---------------------------------------------------

def test_a_month_outside_the_range_is_out_of_range():
    resp = client.get("/api/dashboard", params={"year": 2025, "month": 6})
    assert resp.status_code == 400
    assert error_code(resp) == "out_of_range"


def test_a_missing_parameter_is_a_validation_list():
    resp = client.get("/api/dashboard")
    assert resp.status_code == 422
    assert error_code(resp) == "invalid_request"


def test_only_2027_can_be_planned():
    resp = client.post("/api/generate-plan", json={"year": 2026, "month": 6})
    assert resp.status_code == 400
    assert error_code(resp) == "not_plannable"


def test_a_rejection_needs_a_reason_code():
    resp = client.post("/api/decisions", json={
        "plan_id": NOWHERE, "decisions": [{"plan_item_id": NOWHERE, "decision": "reject"}]})
    assert resp.status_code == 400
    assert error_code(resp) == "reason_required"


def test_a_revert_needs_a_reason():
    resp = client.post("/api/revert-action", json={"audit_log_id": NOWHERE, "reason": "  "})
    assert resp.status_code == 400
    assert error_code(resp) == "reason_required"


# --- against the database -------------------------------------------------

@pytest.mark.db
def test_health_reports_the_database():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert {k: resp.json()[k] for k in ("status", "database")} == {
        "status": "ok", "database": "up"}
    assert "commit" in resp.json()


@pytest.mark.db
def test_the_dashboard_returns_every_field_the_frontend_reads():
    resp = client.get("/api/dashboard", params={"year": 2026, "month": 6})
    assert resp.status_code == 200
    body = resp.json()
    assert {"month", "experiences"} <= set(body)
    assert body["experiences"]
    for e in body["experiences"]:
        assert {"experience_id", "title", "capacity_seats", "seats_sold", "fill_rate",
                "gross_revenue", "net_revenue", "revpas", "goal", "vs_goal_pct"} <= set(e)


@pytest.mark.db
def test_an_unknown_weekday_names_the_allowed_ones():
    resp = client.get("/api/history", params={"year": 2026, "month": 6, "weekday": "Funday"})
    assert resp.status_code == 400
    assert error_code(resp) == "bad_weekday"
    assert "Mon" in resp.json()["detail"]["allowed"]


@pytest.mark.db
@pytest.mark.parametrize("path, params, status, code", [
    ("/api/experiences/calendar", {"experience_id": NOWHERE, "month": 6}, 404,
     "experience_not_found"),
    ("/api/experiences/settings", {"experience_id": NOWHERE}, 404, "experience_not_found"),
    ("/api/plan-run", {"run_id": NOWHERE}, 404, "run_not_found"),
    ("/api/plan", {"plan_id": NOWHERE}, 404, "plan_not_found"),
])
def test_an_unknown_id_is_named_not_empty(path, params, status, code):
    resp = client.get(path, params=params)
    assert resp.status_code == status
    assert error_code(resp) == code


@pytest.mark.db
@pytest.mark.parametrize("path, body, status, code", [
    ("/api/decisions",
     {"plan_id": NOWHERE, "decisions": [{"plan_item_id": NOWHERE, "decision": "approve"}]},
     404, "unknown_plan_items"),
    ("/api/apply-plan", {"plan_id": NOWHERE}, 409, "nothing_to_apply"),
    ("/api/revert-action", {"audit_log_id": NOWHERE, "reason": "test"}, 409, "stale_plan"),
])
def test_a_write_against_nothing_is_refused_with_a_code(rollback_db, path, body, status, code):
    resp = client.post(path, json=body)
    assert resp.status_code == status
    assert error_code(resp) == code


# --- operating metrics ----------------------------------------------------

@pytest.mark.db
def test_ops_metrics_report_runs_calls_errors_and_the_cap():
    resp = client.get("/api/ops/metrics", params={"days": 7})
    assert resp.status_code == 200
    body = resp.json()
    assert {"runs", "model_calls", "errors", "daily_cap", "thresholds"} <= set(body)
    assert {"used", "limit"} <= set(body["daily_cap"])
    for row in body["model_calls"]:
        assert {"role", "model_id", "calls", "errors", "error_rate", "p50_ms"} <= set(row)


def test_ops_metrics_bound_the_window():
    assert client.get("/api/ops/metrics", params={"days": 0}).status_code == 422
    assert client.get("/api/ops/metrics", params={"days": 91}).status_code == 422


@pytest.mark.db
def test_a_plan_carries_its_run_quality():
    from core import db

    row = db.query_one(
        "select plan_id from spreeblick.plan_runs where plan_id is not null limit 1")
    if row is None:
        pytest.skip("no finished run")
    resp = client.get("/api/plan", params={"plan_id": str(row["plan_id"])})
    assert resp.status_code == 200
    assert isinstance(resp.json()["quality"], dict)


@pytest.mark.db
def test_a_plan_carries_chart_data_for_each_experience():
    from api.plan import SLOT_FIELDS
    from core import db

    row = db.query_one(
        "select plan_id from spreeblick.plan_runs where plan_id is not null limit 1")
    if row is None:
        pytest.skip("no finished run")
    body = client.get("/api/plan", params={"plan_id": str(row["plan_id"])}).json()
    assert body["by_experience"]
    for e in body["by_experience"]:
        assert {"items", "insights", "slots", "channels"} <= set(e)
        assert e["slots"], f"{e['title']} has no slots to chart"
        for s in e["slots"]:
            assert set(SLOT_FIELDS) <= set(s)
        for i in e["insights"]:
            assert "insight_metric" in i


@pytest.mark.db
def test_a_run_reports_its_progress():
    from core import db

    row = db.query_one("select id from spreeblick.plan_runs limit 1")
    if row is None:
        pytest.skip("no run")
    body = client.get("/api/plan-run", params={"run_id": str(row["id"])}).json()
    assert isinstance(body["progress"], dict)


@pytest.mark.db
def test_saved_plans_are_listed_newest_first_with_decision_counts():
    body = client.get("/api/plans").json()
    plans = body["plans"]
    if not plans:
        pytest.skip("no saved plan")
    for p in plans:
        assert {"plan_id", "target_month", "created_at", "items", "pending", "approved",
                "edited", "rejected", "applied", "dropped", "review_status"} <= set(p)
        assert p["pending"] + p["approved"] + p["edited"] + p["rejected"] == p["items"]
    created = [p["created_at"] for p in plans]
    assert created == sorted(created, reverse=True)


@pytest.mark.db
def test_a_plan_carries_prices_and_each_items_state():
    from core import db

    row = db.query_one(
        "select plan_id from spreeblick.plan_runs where plan_id is not null limit 1")
    if row is None:
        pytest.skip("no finished run")
    body = client.get("/api/plan", params={"plan_id": str(row["plan_id"])}).json()
    for e in body["by_experience"]:
        assert isinstance(e["prices"], dict)
        for item in e["items"]:
            assert {"final_payload", "applied_at", "decision"} <= set(item)


@pytest.mark.db
def test_deleting_an_unknown_plan_is_named_not_empty(rollback_db):
    resp = client.delete(f"/api/plans/{NOWHERE}")
    assert resp.status_code == 404
    assert error_code(resp) == "plan_not_found"


@pytest.mark.db
def test_an_unknown_goal_cannot_be_edited_or_deleted(rollback_db):
    resp = client.patch(f"/api/goals/{NOWHERE}", json={"target_revpas": 10})
    assert resp.status_code == 404 and error_code(resp) == "goal_not_found"
    resp = client.delete(f"/api/goals/{NOWHERE}")
    assert resp.status_code == 404 and error_code(resp) == "goal_not_found"


@pytest.mark.db
def test_a_goal_is_created_edited_and_deleted_as_the_operators_own(rollback_db):
    from core import db

    exp = db.query_one(
        """select e.id from spreeblick.experiences e
            where exists (select 1 from spreeblick.history h where h.experience_id = e.id
                           and extract(year from h.local_date) = 2026
                           and extract(month from h.local_date) = 7)
              and not exists (select 1 from spreeblick.goals g where g.experience_id = e.id
                               and g.month = '2027-07-01')
            limit 1""")
    if exp is None:
        pytest.skip("no experience free for a July 2027 goal")
    body = {"experience_id": str(exp["id"]), "year": 2027, "month": 7, "target_revpas": 12.5}

    def offered_without_goal():
        page = client.get("/api/goals", params={"year": 2027, "month": 7}).json()
        return {e["experience_id"] for e in page["without_goal"]}

    assert str(exp["id"]) in offered_without_goal()
    created = client.post("/api/goals", json=body)
    assert created.status_code == 200
    assert str(exp["id"]) not in offered_without_goal()
    goal_id = created.json()["goal"]["id"]

    again = client.post("/api/goals", json=body)
    assert again.status_code == 409 and error_code(again) == "goal_exists"

    edited = client.patch(f"/api/goals/{goal_id}", json={"target_revpas": 14})
    assert edited.json()["goal"]["target_revpas"] == 14
    assert client.patch(f"/api/goals/{goal_id}", json={"target_revpas": 0}).status_code == 422

    assert client.delete(f"/api/goals/{goal_id}").status_code == 200
    goals = client.get("/api/goals", params={"year": 2027, "month": 7}).json()["goals"]
    assert goal_id not in {g["id"] for g in goals}


@pytest.mark.db
def test_settings_explain_each_threshold_as_a_plan_uses_it(rollback_db):
    from core import db

    potsdam = db.query_one(
        "select id from spreeblick.experiences where caution = 'conservative' limit 1")
    if potsdam is None:
        pytest.skip("no conservative experience seeded")
    eid = str(potsdam["id"])
    body = client.get("/api/experiences/settings", params={"experience_id": eid}).json()
    t = body["rules"]["thresholds"]
    fill = t["underpriced"]["thresholds"]["min_fill"]
    assert fill["standard"] == 0.95 and fill["yours"] is None
    assert fill["in_use"] == pytest.approx(1.0)    # capped: only a sell-out qualifies
    assert t["quiet"]["thresholds"]["max_ratio_to_peer_avg"]["in_use"] == pytest.approx(0.48)
    assert t["underpriced"]["thresholds"]["min_days_before_sellout"]["unit"] == "days"
    assert body["rules"]["caution_effect"]["factor"] == 1.25

    saved = client.post("/api/experiences/settings", json={
        "experience_id": eid,
        "rule_overrides": {"unexposed": {"thresholds": {"max_fill": 0.5}}}}).json()
    mf = saved["rules"]["thresholds"]["unexposed"]["thresholds"]["max_fill"]
    assert mf["yours"] == 0.5 and mf["in_use"] == pytest.approx(0.4)
