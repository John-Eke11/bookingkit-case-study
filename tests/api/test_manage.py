"""Managing an experience: details, price lists and seats per channel."""
import pytest
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)

CRUISE = "Spree City Cruise"
STREET_ART = "Kreuzberg Street-Art Walk"
DIRECT = "22222222-0000-0000-0000-000000002201"
HOTEL = "22222222-0000-0000-0000-000000002204"
GYG = "22222222-0000-0000-0000-000000002202"


def _id(q, title: str) -> str:
    return str(q("select id from spreeblick.experiences where title = %(t)s", {"t": title})[0]["id"])


def _manage(eid: str) -> dict:
    resp = client.get("/api/experiences/manage", params={"experience_id": eid})
    assert resp.status_code == 200
    return resp.json()


def _problems(resp) -> set[tuple[str, str]]:
    assert resp.status_code == 400, resp.text
    detail = resp.json()["detail"]
    assert detail["error"] == "invalid_experience"
    return {(f["field"], f["error"]) for f in detail["fields"]}


def _audits(q, action: str) -> list[dict]:
    return q("select payload_after from spreeblick.audit_log where action = %(a)s "
             "and plan_item_id is null order by applied_at", {"a": action})


@pytest.mark.db
def test_the_manage_view_shows_prices_by_season_and_every_seat(rollback_db):
    m = _manage(_id(rollback_db, CRUISE))
    assert m["details"]["max_participants"] == 48
    assert m["seats"] == {"capacity": 48, "allocated": 48, "unallocated": 0}
    assert len(m["channels"]) == 4 and all(c["quota_seats"] for c in m["channels"])
    lists = {p["kind"]: p for p in m["price_lists"]}
    assert lists["peak"]["months"] == [6, 7, 8] and lists["peak"]["adult"] == 25.0
    assert "Viator" in m["price_note"]
    assert all(p["note"] is None for p in m["price_lists"])


@pytest.mark.db
def test_one_bad_field_writes_nothing_and_every_bad_field_is_named(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    before = _manage(eid)
    resp = client.patch("/api/experiences/manage", json={
        "experience_id": eid,
        "details": {"title": " ", "timezone": "Europe/Paris", "duration_min": 5},
        "prices": {"peak": {"adult": 12}},
        "channels": [{"channel_id": DIRECT, "quota_seats": 14},
                     {"channel_id": HOTEL, "quota_seats": 3}]})
    assert _problems(resp) == {("details.title", "bad_length"),
                               ("details.timezone", "read_only_field"),
                               ("details.duration_min", "out_of_range"),
                               ("prices.peak.adult", "below_floor"),
                               ("channels", "over_capacity")}
    assert _manage(eid) == before


@pytest.mark.db
def test_a_price_edit_is_saved_audited_and_flags_a_list_plans_cant_propose(rollback_db):
    eid = _id(rollback_db, CRUISE)
    resp = client.patch("/api/experiences/manage", json={
        "experience_id": eid, "prices": {"peak": {"adult": 30, "child": 12.5}}})
    assert resp.status_code == 200, resp.text
    m = resp.json()
    peak = {p["kind"]: p for p in m["price_lists"]}["peak"]
    assert peak["adult"] == 30.0
    assert "36.36% above your standard price" in peak["note"]
    assert any("Viator" in w for w in m["warnings"])
    [audit] = _audits(rollback_db, "edit_prices")
    assert audit["payload_after"]["changes"] == [
        {"kind": "peak", "unit": "adult", "from": 25.0, "to": 30.0}]


@pytest.mark.db
def test_seats_move_between_channels_and_the_calendar_follows(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    resp = client.patch("/api/experiences/manage", json={
        "experience_id": eid,
        "channels": [{"channel_id": DIRECT, "quota_seats": 10},
                     {"channel_id": HOTEL, "quota_seats": 3}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["seats"] == {"capacity": 14, "allocated": 13, "unallocated": 1}
    [audit] = _audits(rollback_db, "edit_channel_seats")
    assert {(c["channel"], c["from"], c["to"]) for c in audit["payload_after"]["changes"]} == {
        ("Direct website", 14, 10), ("Berlin hotel desk", None, 3)}

    cal = client.get("/api/experiences/calendar",
                     params={"experience_id": eid, "month": 6}).json()
    assert {c["name"]: c["quota_seats"] for c in cal["planned"][0]["channels"]} == {
        "Direct website": 10, "Berlin hotel desk": 3}
    assert cal["experience_changes"][0]["what"] == "channel_seats"

    client.patch("/api/experiences/manage", json={
        "experience_id": eid, "channels": [{"channel_id": HOTEL, "quota_seats": 14}]})
    assert {c["name"]: c["quota_seats"] for c in _manage(eid)["channels"]
            if c["quota_seats"]} == {"Berlin hotel desk": 14}


@pytest.mark.db
def test_a_switched_off_channel_keeps_its_seats_but_gets_no_new_ones(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    rollback_db("update spreeblick.channels set active = false where id in (%(d)s::uuid, %(g)s::uuid)",
                {"d": DIRECT, "g": GYG})
    assert _problems(client.patch("/api/experiences/manage", json={
        "experience_id": eid,
        "channels": [{"channel_id": DIRECT, "quota_seats": 10},
                     {"channel_id": GYG, "quota_seats": 4}]})) == {
        (f"channels.{GYG}", "channel_switched_off")}
    assert client.patch("/api/experiences/manage", json={
        "experience_id": eid,
        "channels": [{"channel_id": DIRECT, "quota_seats": 12}]}).status_code == 200


@pytest.mark.db
def test_capacity_changes_planned_appointments_only_and_never_below_the_seats(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    assert _problems(client.patch("/api/experiences/manage", json={
        "experience_id": eid, "details": {"max_participants": 12}})) == {
        ("details.max_participants", "below_allocated")}

    resp = client.patch("/api/experiences/manage", json={
        "experience_id": eid, "details": {"max_participants": 12},
        "channels": [{"channel_id": DIRECT, "quota_seats": 12}]})
    assert resp.status_code == 200, resp.text
    caps = {r["y"]: r["caps"] for r in rollback_db(
        """select extract(year from start_at)::int as y, array_agg(distinct capacity) as caps
             from spreeblick.dates where experience_id = %(e)s::uuid group by 1""", {"e": eid})}
    assert caps == {2026: [14], 2027: [12]}


@pytest.mark.db
def test_seats_a_plan_set_on_one_appointment_count_against_its_capacity(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    date = rollback_db("""select id from spreeblick.dates where experience_id = %(e)s::uuid
                           and extract(year from start_at) = 2027 order by start_at limit 1""",
                       {"e": eid})[0]["id"]
    rollback_db("""insert into spreeblick.channel_allocations
                     (experience_id, channel_id, date_id, quota_seats, valid_from)
                   values (%(e)s::uuid, %(c)s::uuid, %(d)s::uuid, 11, '2027-06-01')""",
                {"e": eid, "c": DIRECT, "d": date})
    assert _problems(client.patch("/api/experiences/manage", json={
        "experience_id": eid,
        "channels": [{"channel_id": DIRECT, "quota_seats": 9},
                     {"channel_id": HOTEL, "quota_seats": 5}]})) == {
        ("channels", "appointment_over_capacity")}
