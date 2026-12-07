"""Appointment series and single appointments in the planned year."""
import pytest
from fastapi.testclient import TestClient

from api import schedule
from main import app

client = TestClient(app)

STREET_ART = "Kreuzberg Street-Art Walk"
POTSDAM = "Potsdam Palaces Day Trip"
SUNDOWNER = "Sundowner Cruise"
DIRECT = "22222222-0000-0000-0000-000000002201"
HOTEL = "22222222-0000-0000-0000-000000002204"


def _id(q, title: str) -> str:
    return str(q("select id from spreeblick.experiences where title = %(t)s", {"t": title})[0]["id"])


def _series(eid: str) -> list[dict]:
    resp = client.get("/api/experiences/series", params={"experience_id": eid})
    assert resp.status_code == 200
    return resp.json()["series"]


def _problems(resp) -> set[tuple[str, str]]:
    assert resp.status_code == 400, resp.text
    return {(f["field"], f["error"]) for f in resp.json()["detail"]["fields"]}


def _appointments(q, eid: str, where: str = "true") -> list[dict]:
    return q(f"""select d.id, to_char(d.start_at at time zone 'Europe/Berlin', 'YYYY-MM-DD HH24:MI')
                        as local, pl.kind, d.series_id
                   from spreeblick.dates d join spreeblick.price_lists pl on pl.id = d.price_list_id
                  where d.experience_id = %(e)s::uuid and extract(year from d.start_at) = 2027
                    and {where} order by d.start_at""", {"e": eid})


def _tuesday_series(eid: str) -> dict:
    return next(s for s in _series(eid) if s["description"] == "Every Tuesday at 14:00")


def test_patterns_round_trip_and_read_as_the_calendar_says_them():
    cases = [
        (schedule.Pattern(repeat="daily"), "FREQ=DAILY", "Daily at 10:00"),
        (schedule.Pattern(repeat="weekly", weekdays=["MO", "WE"]), "FREQ=WEEKLY;BYDAY=MO,WE",
         "Every Monday and Wednesday at 10:00"),
        (schedule.Pattern(repeat="biweekly", weekdays=["SA"]),
         "FREQ=WEEKLY;INTERVAL=2;BYDAY=SA", "Every other Saturday at 10:00"),
        (schedule.Pattern(repeat="monthly", week_of_month=-1, weekday="FR"),
         "FREQ=MONTHLY;BYDAY=-1FR", "The last Friday of each month at 10:00"),
    ]
    for pattern, rrule, text in cases:
        assert schedule.to_rrule(pattern) == rrule
        assert schedule.from_rrule(rrule) == pattern.model_dump(exclude_defaults=True)
        assert schedule.describe(schedule.from_rrule(rrule), "10:00", "2027-06-01", None) == text
    assert schedule.to_rrule(schedule.Pattern(repeat="weekly", weekdays=["WE", "MO"])) == \
        "FREQ=WEEKLY;BYDAY=MO,WE"
    assert schedule.describe({"repeat": "once"}, "09:00", "2027-06-12", "2027-06-12") == \
        "Once on 12 June 2027 at 09:00"


@pytest.mark.db
def test_the_series_list_describes_each_series_and_counts_its_appointments(rollback_db):
    series = _series(_id(rollback_db, STREET_ART))
    assert [s["description"] for s in series] == [
        "Every Tuesday at 14:00", "Every Saturday at 14:00", "Every Thursday at 18:00"]
    assert _tuesday_series(_id(rollback_db, STREET_ART))["appointments"] == 14
    assert all(s["editable"] for s in series)


@pytest.mark.db
def test_a_new_series_gets_season_prices_and_says_it_has_no_history(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    resp = client.post("/api/experiences/series", json={
        "experience_id": eid, "pattern": {"repeat": "weekly", "weekdays": ["WE"]},
        "start_time": "10:00", "starts_on": "2027-06-01", "ends_on": "2027-06-30"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["created"], body["taken_over"]) == (5, 0)
    assert body["series"]["description"] == "Every Wednesday at 10:00, until 30 June 2027"
    assert "One of these appointment times had no appointments last year" in body["notes"][0]
    new = _appointments(rollback_db, eid, "to_char(d.start_at at time zone 'Europe/Berlin', 'HH24:MI') = '10:00'")
    assert [a["local"][:10] for a in new] == [
        "2027-06-02", "2027-06-09", "2027-06-16", "2027-06-23", "2027-06-30"]
    assert {a["kind"] for a in new} == {"peak"}

    cal = client.get("/api/experiences/calendar", params={"experience_id": eid, "month": 6}).json()
    assert {"weekday": "Wed", "slot_time": "10:00"} in cal["gate"]["added"]


@pytest.mark.db
def test_a_series_over_existing_appointments_takes_them_over(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    before = len(_appointments(rollback_db, eid))
    resp = client.post("/api/experiences/series", json={
        "experience_id": eid, "pattern": {"repeat": "weekly", "weekdays": ["TU"]},
        "start_time": "14:00", "starts_on": "2027-07-01"})
    body = resp.json()
    assert (body["created"], body["taken_over"]) == (0, 9)
    assert body["notes"] == ["9 appointments already at these times now belong to this series."]
    assert len(_appointments(rollback_db, eid)) == before


@pytest.mark.db
def test_a_monthly_series_lands_on_the_nth_weekday(rollback_db):
    eid = _id(rollback_db, POTSDAM)
    body = client.post("/api/experiences/series", json={
        "experience_id": eid, "pattern": {"repeat": "monthly", "week_of_month": 2, "weekday": "SU"},
        "start_time": "09:00", "starts_on": "2027-06-01"}).json()
    assert body["created"] == 3
    assert [a["local"] for a in _appointments(
        rollback_db, eid, "extract(isodow from d.start_at at time zone 'Europe/Berlin') = 7")] == [
        "2027-06-13 09:00", "2027-07-11 09:00", "2027-08-08 09:00"]


@pytest.mark.db
def test_a_new_series_needs_a_future_start_and_dates_in_the_planned_months(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    assert _problems(client.post("/api/experiences/series", json={
        "experience_id": eid, "pattern": {"repeat": "weekly", "weekdays": []},
        "start_time": "25:00", "starts_on": "2026-06-01"})) == {
        ("pattern.weekdays", "bad_weekdays"), ("start_time", "bad_time"),
        ("starts_on", "outside_planned_year")}
    assert _problems(client.post("/api/experiences/series", json={
        "experience_id": eid, "pattern": {"repeat": "once"},
        "start_time": "10:00", "starts_on": "2027-10-01"})) == {("pattern", "no_appointments")}


@pytest.mark.db
def test_editing_a_series_from_a_date_leaves_earlier_appointments_alone(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    tuesday = _tuesday_series(eid)
    resp = client.patch(f"/api/series/{tuesday['series_id']}",
                        json={"from_date": "2027-07-01", "start_time": "15:00"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["removed"], body["created"], body["kept_booked"]) == (9, 9, 0)
    assert body["series"]["description"] == "Every Tuesday at 15:00"
    tuesdays = [a["local"] for a in _appointments(
        rollback_db, eid, "extract(isodow from d.start_at at time zone 'Europe/Berlin') = 2")]
    assert tuesdays[:5] == [f"2027-06-{d:02d} 14:00" for d in (1, 8, 15, 22, 29)]
    assert tuesdays[5:] == [f"2027-07-{d:02d} 15:00" for d in (6, 13, 20, 27)] + \
        [f"2027-08-{d:02d} 15:00" for d in (3, 10, 17, 24, 31)]
    descriptions = [s["description"] for s in _series(eid)]
    assert "Every Tuesday at 14:00, until 30 June 2027" in descriptions


@pytest.mark.db
def test_deleting_a_series_keeps_booked_appointments_and_warns_about_getyourguide(rollback_db):
    eid = _id(rollback_db, SUNDOWNER)
    [series] = _series(eid)
    first = _appointments(rollback_db, eid)[0]
    rollback_db("""insert into spreeblick.bookings
                     (date_id, channel_id, created_at, entry_unit, quantity, unit_price_paid)
                   values (%(d)s::uuid, %(c)s::uuid, now(), 'ADULT', 2, 30)""",
                {"d": first["id"], "c": DIRECT})
    resp = client.delete(f"/api/series/{series['series_id']}", params={"from_date": "2027-06-01"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert (body["removed"], body["kept_booked"]) == (91, 1)
    assert "1 booked appointments stay as they were." in body["notes"]
    assert any("GetYourGuide" in n for n in body["notes"])
    assert [a["id"] for a in _appointments(rollback_db, eid)] == [first["id"]]
    assert len(rollback_db("""select 1 from spreeblick.dates where experience_id = %(e)s::uuid
                                and extract(year from start_at) = 2026""", {"e": eid})) == 92


@pytest.mark.db
def test_one_appointment_can_be_deleted_unless_it_has_bookings(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    first, second = _appointments(rollback_db, eid)[:2]
    resp = client.delete(f"/api/appointments/{first['id']}")
    assert resp.status_code == 200 and resp.json()["notes"] == []
    assert first["id"] not in [a["id"] for a in _appointments(rollback_db, eid)]

    rollback_db("""insert into spreeblick.bookings
                     (date_id, channel_id, created_at, entry_unit, quantity, unit_price_paid)
                   values (%(d)s::uuid, %(c)s::uuid, now(), 'ADULT', 1, 19)""",
                {"d": second["id"], "c": DIRECT})
    resp = client.delete(f"/api/appointments/{second['id']}")
    assert resp.status_code == 409
    assert resp.json()["detail"]["error"] == "appointment_has_bookings"


@pytest.mark.db
def test_overriding_one_appointment_shows_on_the_calendar_as_yours(rollback_db):
    eid = _id(rollback_db, STREET_ART)
    first, second = _appointments(rollback_db, eid)[:2]
    resp = client.patch(f"/api/appointments/{first['id']}", json={
        "price_list": "off_peak", "start_time": "16:00",
        "channels": [{"channel_id": DIRECT, "quota_seats": 10},
                     {"channel_id": HOTEL, "quota_seats": 4}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["price_list"] == "off_peak"

    cal = client.get("/api/experiences/calendar", params={"experience_id": eid, "month": 6}).json()
    row = next(r for r in cal["planned"] if r["date_id"] == first["id"])
    assert row["slot_time"] == "16:00" and row["price_list"] == "off_peak"
    assert row["series_id"] == first["series_id"]
    assert {c["name"]: c["quota_seats"] for c in row["channels"]} == {
        "Direct website": 10, "Berlin hotel desk": 4}
    changes = {c["what"]: c for c in row["changes"]}
    assert set(changes) == {"price_list", "start_time", "channel_seats"}
    assert all(c["source"] == "you" for c in row["changes"])
    assert changes["price_list"]["from"] == first["kind"] and changes["price_list"]["to"] == "off_peak"

    assert _problems(client.patch(f"/api/appointments/{second['id']}", json={
        "channels": [{"channel_id": DIRECT, "quota_seats": 15}]})) == {("channels", "over_capacity")}

    cruise = _id(rollback_db, "Spree City Cruise")
    ten = _appointments(rollback_db, cruise)[0]
    assert ten["local"].endswith("10:00")
    assert _problems(client.patch(f"/api/appointments/{ten['id']}",
                                  json={"start_time": "11:00"})) == {("start_time", "time_taken")}
