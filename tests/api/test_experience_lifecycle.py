"""Adding experiences, making them inactive and active again, and resetting the account."""
import json

import pytest
from fastapi.testclient import TestClient

from guardrails import hard_limits
from main import app
from rules import candidates
from scripts import reset_seed

client = TestClient(app)

DIRECT = "22222222-0000-0000-0000-000000002201"
HOTEL = "22222222-0000-0000-0000-000000002204"
STREET_ART = "Kreuzberg Street-Art Walk"
NEW = {
    "details": {"title": "Tempelhof Bike Tour", "duration_min": 180, "max_participants": 12,
                "operating_months": [5, 6, 7, 8, 9]},
    "limits": {"floor_price": 25},
    "prices": {"standard": {"adult": 35, "child": 18}, "off_peak": {"adult": 30, "child": 15},
               "peak": {"adult": 39, "child": 20}},
    "channels": [{"channel_id": DIRECT, "quota_seats": 8},
                 {"channel_id": HOTEL, "quota_seats": 4}],
}


def _id(q, title: str) -> str:
    return str(q("select id from spreeblick.experiences where title = %(t)s", {"t": title})[0]["id"])


def _titles(status: str = "active") -> list[str]:
    return [e["title"] for e in client.get("/api/experiences", params={"status": status})
            .json()["experiences"]]


def _problems(resp) -> set[tuple[str, str]]:
    assert resp.status_code == 400, resp.text
    return {(f["field"], f["error"]) for f in resp.json()["detail"]["fields"]}


@pytest.mark.db
def test_the_list_shows_active_experiences_with_their_history(rollback_db):
    body = client.get("/api/experiences").json()
    assert body["counts"] == {"active": 4, "inactive": 0}
    assert all(e["has_history"] and e["appointments"] > 0 for e in body["experiences"])


@pytest.mark.db
def test_a_new_experience_starts_with_prices_and_seats_but_no_history(rollback_db):
    resp = client.post("/api/experiences", json=NEW)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "active" and body["details"]["timezone"] == "Europe/Berlin"
    assert body["details"]["min_participants"] == 1
    assert body["limits"] == {"floor_price": 25.0, "max_move_pct": 15.0, "caution": "balanced"}
    assert {p["kind"]: p["adult"] for p in body["price_lists"]} == {
        "standard": 35.0, "off_peak": 30.0, "peak": 39.0}
    assert body["seats"] == {"capacity": 12, "allocated": 12, "unallocated": 0}
    assert "no bookings from last year" in body["notes"][0]

    listed = next(e for e in client.get("/api/experiences").json()["experiences"]
                  if e["title"] == "Tempelhof Bike Tour")
    assert (listed["has_history"], listed["appointments"]) == (False, 0)

    series = client.post("/api/experiences/series", json={
        "experience_id": body["experience_id"], "pattern": {"repeat": "weekly", "weekdays": ["SA"]},
        "start_time": "10:00", "starts_on": "2027-06-01"}).json()
    assert series["created"] == 13 and "had no appointments last year" in series["notes"][0]


@pytest.mark.db
def test_a_new_experience_is_checked_in_full_before_anything_is_saved(rollback_db):
    bad = {**NEW, "details": {"title": "Bike", "duration_min": 180, "max_participants": 10},
           "limits": {"caution": "reckless"},
           "prices": {**NEW["prices"], "peak": {"adult": 5}}}
    assert _problems(client.post("/api/experiences", json=bad)) == {
        ("details.operating_months", "required"), ("limits.caution", "bad_caution"),
        ("limits.floor_price", "required"), ("prices.peak.child", "required"),
        ("channels", "over_capacity")}
    assert len(_titles("all")) == 4


@pytest.mark.db
def test_an_inactive_experience_leaves_plans_and_goals_but_keeps_its_setup(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    before = client.get("/api/experiences/manage", params={"experience_id": eid}).json()

    resp = client.patch(f"/api/experiences/{eid}/status", json={"status": "inactive"})
    assert resp.status_code == 200 and "stay as they are" in resp.json()["notes"][0]
    assert STREET_ART not in _titles() and _titles("inactive") == [STREET_ART]
    assert STREET_ART not in [e["title"] for e in candidates._experiences()]

    goals = client.get("/api/goals", params={"year": 2027, "month": 6}).json()
    assert STREET_ART not in [g["title"] for g in goals["goals"] + goals["without_goal"]]
    refused = client.post("/api/goals", json={"experience_id": eid, "year": 2027, "month": 7,
                                              "target_revpas": 9})
    assert refused.status_code == 409

    verdict = hard_limits.apply_guardrails(
        {"experience_id": eid, "action_type": "assign_price_list",
         "payload": {"target_kind": "peak"}}, 6)
    assert verdict["rejected_by"] == "experience_inactive"

    dash = client.get("/api/dashboard", params={"year": 2026, "month": 6}).json()
    assert {e["title"]: e["status"] for e in dash["experiences"]}[STREET_ART] == "inactive"
    rows = client.get("/api/history", params={"year": 2026, "month": 6, "experience_id": eid,
                                              "page_size": 5}).json()["rows"]
    assert rows and {(r["experience_id"], r["experience_status"]) for r in rows} == {
        (eid, "inactive")}
    after = client.get("/api/experiences/manage", params={"experience_id": eid}).json()
    assert {**after, "status": "active"} == before

    client.patch(f"/api/experiences/{eid}/status", json={"status": "active"})
    assert STREET_ART in _titles()
    assert [r["action"] for r in rollback_db(
        "select payload_after->>'status' as action from spreeblick.audit_log "
        "where action = 'set_experience_status' order by applied_at")] == ["inactive", "active"]


@pytest.mark.db
def test_reset_brings_back_the_starting_data_and_removes_what_was_added(rollback_db):
    data = json.loads(reset_seed.SNAPSHOT.read_text())
    eid = _id(rollback_db, STREET_ART)
    client.post("/api/experiences", json=NEW)
    client.patch("/api/experiences/manage", json={
        "experience_id": eid, "prices": {"peak": {"adult": 24}},
        "channels": [{"channel_id": DIRECT, "quota_seats": 11},
                     {"channel_id": HOTEL, "quota_seats": 3}]})
    tuesday = next(s for s in client.get("/api/experiences/series", params={"experience_id": eid})
                   .json()["series"] if s["description"] == "Every Tuesday at 14:00")
    client.delete(f"/api/series/{tuesday['series_id']}", params={"from_date": "2027-06-01"})
    client.patch(f"/api/experiences/{eid}/status", json={"status": "inactive"})

    reset_seed.restore(data)

    for table, key in reset_seed.TABLES.items():
        now = rollback_db(f"select * from spreeblick.{table} order by {key}")
        assert json.loads(json.dumps(now, default=str)) == data[table], table
    assert rollback_db("select count(*)::int as n from spreeblick.audit_log")[0]["n"] == 0
