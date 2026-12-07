"""A planned appointment's change log, and the bookings made after each change."""
import pytest
from fastapi.testclient import TestClient

import actions
from main import app

client = TestClient(app)

CITY = "11111111-1111-1111-1111-111111111101"
DIRECT = "22222222-0000-0000-0000-000000002201"
GYG = "22222222-0000-0000-0000-000000002202"


def _at(q, audit_id: str, when: str) -> None:
    q("update spreeblick.audit_log set applied_at = %(t)s where id = %(i)s::uuid",
      {"t": when, "i": audit_id})


def _book(q, date_id: str, channel: str, seats: int, when: str) -> None:
    q("""insert into spreeblick.bookings
           (date_id, channel_id, created_at, entry_unit, quantity, unit_price_paid)
         values (%(d)s::uuid, %(c)s::uuid, %(t)s, 'ADULT', %(n)s, 25)""",
      {"d": date_id, "c": channel, "t": when, "n": seats})


def _log(date_id: str) -> list[dict]:
    cal = client.get("/api/experiences/calendar", params={"experience_id": CITY, "month": 6}).json()
    return next(r for r in cal["planned"] if r["date_id"] == date_id)["change_log"]


@pytest.mark.db
def test_each_change_is_logged_in_order_with_the_bookings_made_after_it(rollback_db):
    q = rollback_db
    date_id = q("""select date_id from spreeblick.history where experience_id = %(e)s::uuid
                    and local_date = '2027-06-01' order by slot_time limit 1""",
                {"e": CITY})[0]["date_id"]
    plan = q("""insert into spreeblick.plans (target_month, baseline_month)
                values ('2027-06-01', '2026-06-01') returning id""")[0]["id"]
    item = q("""insert into spreeblick.plan_items
                  (plan_id, experience_id, rule_code, action_type, proposed_payload, reasoning)
                values (%(p)s::uuid, %(e)s::uuid, 'underpriced', 'assign_price_list',
                        '{}'::jsonb, 'fills early') returning id""",
             {"p": plan, "e": CITY})[0]["id"]

    # 10:00 a recommendation sets peak; a booking follows.
    applied = actions.command_for(
        {"id": item, "experience_id": CITY, "action_type": "assign_price_list",
         "rule_code": "underpriced", "target_month": "2027-06-01",
         "payload": {"target_kind": "peak", "date_ids": [date_id]}}, "approved").apply()
    _at(q, applied["audit_log_id"], "2026-12-01T10:00:00Z")
    _book(q, date_id, GYG, 2, "2026-12-01T10:30:00Z")

    # 11:00 she goes back to standard; another booking follows.
    undone = actions.revert_action(applied["audit_log_id"], "back to standard")
    _at(q, undone["audit_log_id"], "2026-12-01T11:00:00Z")
    _book(q, date_id, DIRECT, 3, "2026-12-01T11:30:00Z")
    _book(q, date_id, DIRECT, 1, "2026-12-01T11:45:00Z")

    # 12:00 she changes the seats on this appointment; 13:00 the standard price for all.
    assert client.patch(f"/api/appointments/{date_id}", json={
        "channels": [{"channel_id": DIRECT, "quota_seats": 25},
                     {"channel_id": "22222222-0000-0000-0000-000000002204", "quota_seats": 5},
                     {"channel_id": GYG, "quota_seats": 10},
                     {"channel_id": "22222222-0000-0000-0000-000000002203", "quota_seats": 8}],
    }).status_code == 200
    seats_id = q("select id from spreeblick.audit_log where action = 'set_quota'")[0]["id"]
    _at(q, seats_id, "2026-12-01T12:00:00Z")
    assert client.patch("/api/experiences/manage", json={
        "experience_id": CITY, "prices": {"standard": {"adult": 23}}}).status_code == 200
    prices_id = q("select id from spreeblick.audit_log where action = 'edit_prices'")[0]["id"]
    _at(q, prices_id, "2026-12-01T13:00:00Z")

    log = _log(date_id)
    assert [(e["what"], e["scope"], e["source"]) for e in log] == [
        ("prices", "experience", "you"),
        ("channel_seats", "appointment", "you"),
        ("price_list", "appointment", "you"),
        ("price_list", "appointment", "recommendations"),
    ]
    prices, seats, back, peak = log
    assert prices["changes"] == [{"kind": "standard", "unit": "adult", "from": 22.0, "to": 23.0}]
    assert {s["channel"]: (s["from"], s["to"]) for s in seats["seats"]} == {
        "Direct website": (20, 25), "GetYourGuide": (15, 10)}
    assert (back["from"], back["to"]) == ("peak", "standard")
    assert (peak["from"], peak["to"], peak["plan_id"]) == ("standard", "peak", plan)

    assert peak["bookings"] == {"count": 1, "seats": 2, "by_channel": [
        {"channel": "GetYourGuide", "bookings": 1, "seats": 2}]}
    assert back["bookings"] == {"count": 2, "seats": 4, "by_channel": [
        {"channel": "Direct website", "bookings": 2, "seats": 4}]}
    assert seats["bookings"]["count"] == prices["bookings"]["count"] == 0


@pytest.mark.db
def test_an_appointment_nobody_changed_has_an_empty_log(rollback_db):
    cal = client.get("/api/experiences/calendar", params={"experience_id": CITY, "month": 6}).json()
    assert all(r["change_log"] == [] for r in cal["planned"])
