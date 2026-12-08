"""The daily run cap and the versions each run records."""
import pytest
from fastapi.testclient import TestClient

from core import config, db
from core.errors import RateLimited
from llm import prompts
from storage import plan_runs

pytestmark = pytest.mark.db


def _clear_today(query) -> None:
    """Move today's runs out of the cap window."""
    query("""update spreeblick.plan_runs set started_at = started_at - interval '2 days'
              where started_at > now() - interval '24 hours'""")
    query("""update spreeblick.plan_runs set status = 'failed', error = 'test',
                    finished_at = now() where status = 'generating'""")


def _past_run(query, month: str) -> None:
    query("""insert into spreeblick.plan_runs
               (vendor_id, target_month, baseline_month, status, error, finished_at)
             values (%(v)s::uuid, %(m)s::date, %(m)s::date - interval '1 year',
                     'failed', 'test', now())""", {"v": config.VENDOR_ID, "m": month})


def test_runs_up_to_the_cap_start(rollback_db, monkeypatch):
    _clear_today(rollback_db)
    monkeypatch.setattr(config, "MAX_PLAN_RUNS_PER_DAY", 2)
    _past_run(rollback_db, "2027-07-01")
    assert plan_runs.start(2027, 6)["already_running"] is False


def test_a_run_past_the_cap_is_refused_with_a_retry_time(rollback_db, monkeypatch):
    _clear_today(rollback_db)
    monkeypatch.setattr(config, "MAX_PLAN_RUNS_PER_DAY", 2)
    _past_run(rollback_db, "2027-07-01")
    _past_run(rollback_db, "2027-08-01")
    with pytest.raises(RateLimited) as e:
        plan_runs.start(2027, 6)
    assert 60 <= e.value.retry_after <= 24 * 3600


def test_joining_a_run_in_flight_is_not_refused_by_the_cap(rollback_db, monkeypatch):
    _clear_today(rollback_db)
    monkeypatch.setattr(config, "MAX_PLAN_RUNS_PER_DAY", 1)
    first = plan_runs.start(2027, 6)
    again = plan_runs.start(2027, 6)
    assert again["already_running"] is True
    assert again["id"] == first["id"]


def test_a_cap_of_zero_stops_generation(rollback_db, monkeypatch):
    _clear_today(rollback_db)
    monkeypatch.setattr(config, "MAX_PLAN_RUNS_PER_DAY", 0)
    with pytest.raises(RateLimited):
        plan_runs.start(2027, 6)


def test_the_endpoint_answers_429_with_retry_after(rollback_db, monkeypatch):
    from main import app

    from api import plan as plan_api

    _clear_today(rollback_db)
    monkeypatch.setattr(config, "MAX_PLAN_RUNS_PER_DAY", 0)
    monkeypatch.setattr(plan_api, "_month", lambda y, m: {"plan_id": None, "without_goal": []})
    resp = TestClient(app).post("/api/generate-plan", json={"year": 2027, "month": 6})
    assert resp.status_code == 429
    assert resp.json()["error"] == "rate_limited"
    assert int(resp.headers["Retry-After"]) >= 60


def test_a_run_records_the_prompts_and_models_behind_it(rollback_db, monkeypatch):
    _clear_today(rollback_db)
    run = plan_runs.start(2027, 6)
    row = db.query_one("select versions from spreeblick.plan_runs where id = %(i)s::uuid",
                       {"i": run["id"]})
    assert row["versions"] == prompts.versions()
    assert set(row["versions"]["prompts"]) == set(config.MODEL_FOR_ROLE)


def test_a_prompt_edit_changes_its_version(monkeypatch):
    before = prompts.versions()["prompts"]["grounder"]
    monkeypatch.setattr(prompts, "prompt", lambda name: "edited")
    assert prompts.versions()["prompts"]["grounder"] != before


def test_progress_is_recorded_only_while_a_run_is_generating(rollback_db):
    _clear_today(rollback_db)
    run_id = str(plan_runs.start(2027, 7)["id"])

    plan_runs.progress(run_id, "insights", 3, 16)
    row = db.query_one("select progress from spreeblick.plan_runs where id = %(i)s::uuid",
                       {"i": run_id})
    assert row["progress"] == {"stage": "insights", "done": 3, "total": 16}

    plan_runs.fail(run_id, "test")
    plan_runs.progress(run_id, "planning")
    row = db.query_one("select progress from spreeblick.plan_runs where id = %(i)s::uuid",
                       {"i": run_id})
    assert row["progress"]["stage"] == "insights"
