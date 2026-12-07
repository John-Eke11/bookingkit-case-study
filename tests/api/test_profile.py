"""The business profile: details, channel switches and season bands."""
import pytest
from fastapi.testclient import TestClient

from api import profile
from main import app

client = TestClient(app)
SEEDED = {"1": "low", "2": "low", "3": "low", "4": "mid", "5": "mid", "6": "high",
          "7": "high", "8": "high", "9": "mid", "10": "mid", "11": "low", "12": "low"}


def _problems(resp) -> set[tuple[str, str]]:
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert detail["error"] == "invalid_profile"
    return {(f["field"], f["error"]) for f in detail["fields"]}


def test_season_runs_join_across_the_year_end():
    assert profile._ranges(SEEDED) == [("low", 11, 3), ("mid", 4, 5), ("high", 6, 8),
                                       ("mid", 9, 10)]
    assert profile._ranges(dict.fromkeys(SEEDED, "mid")) == [("mid", 1, 12)]
    assert profile._seasons([{"band": b, "month_from": lo, "month_to": hi}
                             for b, lo, hi in profile._ranges(SEEDED)]) == SEEDED


@pytest.mark.db
def test_the_profile_names_the_owner_the_channels_and_every_month(rollback_db):
    p = client.get("/api/profile").json()
    assert p["vendor"]["owner_name"] and p["vendor"]["currency"] == "EUR"
    assert len(p["channels"]) == 4
    assert {c["name"]: c["experiences_allocated"] for c in p["channels"]}["Direct website"] == 4
    assert sorted(p["seasons"], key=int) == [str(m) for m in range(1, 13)]


@pytest.mark.db
def test_one_bad_field_writes_nothing_and_every_bad_field_is_named(rollback_db):
    before = client.get("/api/profile").json()
    resp = client.patch("/api/profile", json={"vendor": {
        "city": "Potsdam", "currency": "USD", "service_email": "not-an-email",
        "country": "Germany", "name": "  "}})
    assert _problems(resp) == {("vendor.currency", "read_only_field"),
                               ("vendor.service_email", "bad_email"),
                               ("vendor.country", "bad_country"),
                               ("vendor.name", "bad_length")}
    assert client.get("/api/profile").json() == before


@pytest.mark.db
def test_seasons_need_a_band_for_all_twelve_months(rollback_db):
    short = {k: v for k, v in SEEDED.items() if k != "12"}
    assert ("seasons", "twelve_months_required") in _problems(
        client.patch("/api/profile", json={"seasons": short}))
    assert ("seasons", "bad_band") in _problems(
        client.patch("/api/profile", json={"seasons": {**SEEDED, "6": "peak"}}))


@pytest.mark.db
def test_an_edit_is_saved_and_audited_once_per_group(rollback_db):
    from core import db

    hotel = next(c for c in client.get("/api/profile").json()["channels"]
                 if c["name"] == "Berlin hotel desk")
    audits = db.query_one("select count(*)::int as n from spreeblick.audit_log")["n"]
    resp = client.patch("/api/profile", json={
        "vendor": {"owner_name": "Katrin Lehmann", "city": "Potsdam", "country": "de"},
        "channels": [{"id": hotel["id"], "active": False}],
        "seasons": {**SEEDED, "9": "high"}})
    assert resp.status_code == 200
    p = resp.json()
    assert p["vendor"]["city"] == "Potsdam" and p["vendor"]["country"] == "DE"
    assert not next(c for c in p["channels"] if c["id"] == hotel["id"])["active"]
    assert p["seasons"]["9"] == "high"
    # owner_name was unchanged, so three groups changed and three rows were written
    assert db.query_one("select count(*)::int as n from spreeblick.audit_log")["n"] == audits + 3


@pytest.mark.db
def test_switching_a_channel_off_keeps_its_seats_and_stops_moves_to_it(rollback_db):
    from actions import quota
    from core import db
    from core.errors import StalePlan
    from rules import candidates

    move = next(c for c in candidates.build(2027, 6)["candidates"]
                if c["rule_code"] == "unexposed")["payload"]
    assert move["add_channel"] == "Berlin hotel desk"
    hotel = next(c for c in client.get("/api/profile").json()["channels"]
                 if c["name"] == "Berlin hotel desk")
    seats = db.query("""select id, quota_seats from spreeblick.channel_allocations
                         where channel_id = %(c)s::uuid order by id""", {"c": hotel["id"]})

    client.patch("/api/profile", json={"channels": [{"id": hotel["id"], "active": False}]})

    assert db.query("""select id, quota_seats from spreeblick.channel_allocations
                        where channel_id = %(c)s::uuid order by id""",
                    {"c": hotel["id"]}) == seats
    with pytest.raises(StalePlan):
        quota._assert_destination_active(move)
    after = next(c for c in candidates.build(2027, 6)["candidates"]
                 if c["rule_code"] == "unexposed")["payload"]
    assert after["add_channel"] == "GetYourGuide"
