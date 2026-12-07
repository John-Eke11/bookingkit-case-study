"""Apply then revert against the live schema, rolled back."""
import datetime as dt

import pytest

import actions
from actions import base
from core import db
from core.errors import GuardrailRejection

pytestmark = pytest.mark.db

REASON = "round-trip test"
BEFORE_THE_SEASON = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    """Fix the clock before the 2027 season."""
    monkeypatch.setattr(base, "_now", lambda: BEFORE_THE_SEASON)


def _apply(item: dict) -> dict:
    return actions.command_for(item, REASON).apply()


def _item(action_type: str) -> dict:
    """A 2027 plan item of this type."""
    row = db.query_one(
        """select pi.id, pi.experience_id, pi.action_type, pi.rule_code,
                  pi.proposed_payload as payload, p.target_month
             from spreeblick.plan_items pi join spreeblick.plans p on p.id = pi.plan_id
            where pi.action_type = %(a)s and extract(year from p.target_month) = 2027
              and jsonb_array_length(pi.proposed_payload->'date_ids') > 0
            limit 1""", {"a": action_type})
    if row is None:
        pytest.skip(f"no 2027 {action_type} plan item seeded")
    return row


def _another_change(item: dict) -> dict:
    """The same change, not tied to a plan item."""
    return {**item, "id": None}


def _dates(date_ids: list[str]) -> dict:
    return {r["id"]: (r["price_list_id"], r["start_at"]) for r in db.query(
        """select id, price_list_id, start_at from spreeblick.dates
            where id = any(%(d)s::uuid[])""", {"d": date_ids})}


def _allocations(experience_id: str) -> set[tuple]:
    return {tuple(r.values()) for r in db.query(
        """select id, channel_id, date_id, quota_seats, valid_from, valid_to,
                  release_days_before
             from spreeblick.channel_allocations where experience_id = %(e)s::uuid""",
        {"e": experience_id})}


def test_a_price_list_change_reverts_to_the_exact_prior_state(rollback_db):
    item = _item("assign_price_list")
    ids = item["payload"]["date_ids"]
    before = _dates(ids)

    out = _apply(item)
    assert out["dates_changed"] == len(ids)
    actions.revert_action(out["audit_log_id"], REASON)

    assert _dates(ids) == before


def test_a_quota_change_reverts_to_the_exact_prior_state(rollback_db):
    item = _item("set_quota")
    before = _allocations(item["experience_id"])

    out = _apply(item)
    assert out["allocations_written"] > 0
    assert _allocations(item["experience_id"]) != before
    actions.revert_action(out["audit_log_id"], REASON)

    assert _allocations(item["experience_id"]) == before


def test_an_unexposed_move_writes_both_channels_and_reverts(rollback_db):
    from rules import candidates
    unex = next(c for c in candidates.build(2027, 6)["candidates"]
                if c["rule_code"] == "unexposed")
    dates = [r["date_id"] for r in db.query(
        """select date_id from spreeblick.history where experience_id = %(e)s::uuid
            and local_date between '2027-06-01' and '2027-06-30'""",
        {"e": unex["experience_id"]})]
    item = {"id": None, "experience_id": unex["experience_id"], "action_type": "set_quota",
            "rule_code": "unexposed", "target_month": "2027-06-01",
            "payload": {**unex["payload"], "date_ids": dates}}
    before = _allocations(item["experience_id"])

    out = _apply(item)
    assert out["allocations_written"] == 2 * len(dates)
    actions.revert_action(out["audit_log_id"], REASON)
    assert _allocations(item["experience_id"]) == before


def test_reverting_a_quota_change_on_dates_that_already_had_one(rollback_db):
    item = _item("set_quota")
    original = _allocations(item["experience_id"])
    first = _apply(item)
    after_first = _allocations(item["experience_id"])
    second = _apply(_another_change(item))

    actions.revert_action(second["audit_log_id"], REASON)
    assert _allocations(item["experience_id"]) == after_first

    actions.revert_action(first["audit_log_id"], REASON)
    assert _allocations(item["experience_id"]) == original


def test_reverting_one_quota_change_leaves_another_on_the_same_dates(rollback_db):
    item = _item("set_quota")
    original = _allocations(item["experience_id"])
    first = _apply(item)
    first_rows = _allocations(item["experience_id"]) - original
    _apply(_another_change(item))
    both = _allocations(item["experience_id"])

    actions.revert_action(first["audit_log_id"], REASON)

    assert _allocations(item["experience_id"]) == both - first_rows


def test_a_time_move_reverts_only_the_departure_it_moved(rollback_db):
    exp = db.query_one(
        """select id from spreeblick.experiences
            where 6 = any(operating_months) and not coalesce(excluded_from_automation, false)
            limit 1""")
    dates = db.query(
        """select id from spreeblick.dates d
            where d.experience_id = %(e)s::uuid and d.start_at >= '2027-06-01'
              and d.start_at < '2027-07-01'
              and not exists (select 1 from spreeblick.bookings b where b.date_id = d.id)
            order by d.start_at limit 2""", {"e": exp["id"]})
    if len(dates) < 2:
        pytest.skip("need two unbooked June 2027 departures")
    ids = [d["id"] for d in dates]
    item = {"id": None, "experience_id": exp["id"], "action_type": "move_time",
            "rule_code": "quiet", "target_month": "2027-06-01",
            "payload": {"date_ids": ids, "new_start_at": "2027-06-30T23:00:00+00:00"}}
    before = _dates(ids)

    out = _apply(item)
    assert _dates(ids)[ids[0]][1] != before[ids[0]][1]
    actions.revert_action(out["audit_log_id"], REASON)

    assert _dates(ids) == before


def test_a_reverted_change_cannot_be_reverted_again(rollback_db):
    out = _apply(_item("assign_price_list"))
    actions.revert_action(out["audit_log_id"], REASON)
    with pytest.raises(GuardrailRejection) as e:
        actions.revert_action(out["audit_log_id"], REASON)
    assert e.value.rejected_by == "already_reverted"


def test_every_action_type_has_an_undo():
    assert set(actions.ACTIONS) == {"assign_price_list", "set_quota", "move_time"}
    for name, action in actions.ACTIONS.items():
        assert action.name == name


def test_the_apply_endpoint_dispatches_every_item_and_each_reverts(rollback_db):
    from api import apply as apply_api

    plan = db.query_one(
        """select p.id from spreeblick.plans p join spreeblick.plan_items pi on pi.plan_id = p.id
            where extract(year from p.target_month) = 2027
            group by p.id order by count(*) desc limit 1""")
    if plan is None:
        pytest.skip("no 2027 plan seeded")
    db.query("""update spreeblick.plan_items set decision = 'approved'
                 where plan_id = %(p)s::uuid""", {"p": plan["id"]})
    before = db.query("""select id, price_list_id, start_at from spreeblick.dates
                          where start_at >= '2027-01-01' order by id""")
    quotas = db.query("select id from spreeblick.channel_allocations order by id")

    out = apply_api.apply_plan(apply_api.Apply(plan_id=str(plan["id"])))
    assert out["applied"], out["refused"]
    for a in out["applied"]:
        actions.revert_action(a["audit_log_id"], REASON)

    assert db.query("""select id, price_list_id, start_at from spreeblick.dates
                        where start_at >= '2027-01-01' order by id""") == before
    assert db.query("select id from spreeblick.channel_allocations order by id") == quotas


@pytest.mark.parametrize("action, row", [
    ("set_quota", {"payload_before": None, "payload_after": {"date_ids": ["d1"]}}),
    ("move_time", {"payload_before": {"start_at": "2027-06-01T10:00:00+00:00"},
                   "payload_after": {}}),
])
def test_an_audit_row_without_what_apply_wrote_is_refused_not_guessed(action, row):
    with pytest.raises(GuardrailRejection) as e:
        actions.ACTIONS[action].undo(lambda *a, **k: [], row)
    assert e.value.rejected_by == "not_revertible"


@pytest.mark.parametrize("target_month, last_day", [
    ("2027-06-01", "2027-06-30"), ("2027-07-01", "2027-07-31"), ("2027-08-01", "2027-08-31"),
])
def test_a_quota_without_dates_is_valid_for_the_whole_target_month(target_month, last_day):
    item = {"id": None, "experience_id": "E1", "action_type": "set_quota",
            "target_month": target_month,
            "payload": {"date_ids": ["d1"],
                        "allocations": [{"channel_id": "c1", "quota_seats": 4}]}}
    action = actions.command_for(item, REASON)
    assert (action.valid_from, action.valid_to) == (target_month, last_day)


def test_a_quota_payload_with_its_own_dates_keeps_them():
    item = {"id": None, "experience_id": "E1", "action_type": "set_quota",
            "target_month": "2027-06-01",
            "payload": {"date_ids": ["d1"], "valid_from": "2027-06-10",
                        "valid_to": "2027-06-20",
                        "allocations": [{"channel_id": "c1", "quota_seats": 4}]}}
    action = actions.command_for(item, REASON)
    assert (action.valid_from, action.valid_to) == ("2027-06-10", "2027-06-20")


def test_a_revert_leaves_departures_already_past_as_they_are(rollback_db, monkeypatch):
    item = _item("assign_price_list")
    ids = item["payload"]["date_ids"]
    before = _dates(ids)
    out = _apply(item)
    applied = _dates(ids)

    starts = sorted(applied[d][1] for d in ids)
    middle = dt.datetime.fromisoformat(starts[len(starts) // 2])
    monkeypatch.setattr(base, "_now", lambda: middle)
    result = actions.revert_action(out["audit_log_id"], REASON)

    now = _dates(ids)
    past = [d for d in ids if dt.datetime.fromisoformat(applied[d][1]) <= middle]
    future = [d for d in ids if d not in past]
    assert past and future
    assert all(now[d] == applied[d] for d in past)
    assert all(now[d] == before[d] for d in future)
    assert (result["dates_restored"], result["dates_left_as_is"]) == (len(future), len(past))


# --- one live apply per item ----------------------------------------------

def test_the_database_refuses_a_second_live_apply_of_one_item(rollback_db):
    import psycopg

    item = _item("assign_price_list")
    _apply(item)
    with pytest.raises(psycopg.errors.UniqueViolation):
        _apply(item)


def test_an_item_can_be_applied_again_after_its_revert(rollback_db):
    item = _item("assign_price_list")
    actions.revert_action(_apply(item)["audit_log_id"], REASON)
    assert _apply(item)["dates_changed"] > 0


def test_a_duplicate_apply_is_reported_as_already_applied(rollback_db, monkeypatch):
    from api import apply as apply_api

    item = {**_item("set_quota"), "decision": "approved"}
    monkeypatch.setattr(apply_api, "_pending_items", lambda plan_id, ids=None: [item, item])
    out = apply_api.apply_plan(apply_api.Apply(plan_id="p"))

    assert len(out["applied"]) == 1
    assert [r["reason"] for r in out["refused"]] == ["already_applied"]


def test_apply_holds_a_lock_per_plan(rollback_db, monkeypatch):
    from contextlib import contextmanager

    from api import apply as apply_api

    taken = []

    @contextmanager
    def lock(namespace, key):
        taken.append((namespace, key))
        yield

    monkeypatch.setattr(db, "advisory_lock", lock)
    monkeypatch.setattr(apply_api, "_pending_items", lambda plan_id, ids=None: [])
    with pytest.raises(Exception):
        apply_api.apply_plan(apply_api.Apply(plan_id="plan-1"))
    assert taken == [("apply_plan", "plan-1")]


def test_apply_plan_touches_only_the_items_named(rollback_db):
    from fastapi.testclient import TestClient

    from main import app

    plan = db.query_one(
        """select pi.plan_id from spreeblick.plan_items pi
             join spreeblick.plans p on p.id = pi.plan_id
            where extract(year from p.target_month) = 2027
              and not exists (select 1 from spreeblick.audit_log al
                               where al.plan_item_id = pi.id and al.reverted_at is null)
            group by pi.plan_id having count(*) >= 2 limit 1""")
    if plan is None:
        pytest.skip("no 2027 plan with two unapplied items")
    ids = [str(r["id"]) for r in db.query(
        """select id from spreeblick.plan_items pi where plan_id = %(p)s::uuid
              and not exists (select 1 from spreeblick.audit_log al
                               where al.plan_item_id = pi.id and al.reverted_at is null)
            order by id""",
        {"p": plan["plan_id"]})]
    rollback_db("update spreeblick.plan_items set decision = 'approved' "
                "where id = any(%(i)s::uuid[])", {"i": ids})

    body = TestClient(app).post("/api/apply-plan", json={
        "plan_id": str(plan["plan_id"]), "plan_item_ids": ids[:1]}).json()

    touched = {r["plan_item_id"] for r in body["applied"] + body["refused"]}
    assert touched == {ids[0]}


def test_an_undone_item_can_be_applied_again(rollback_db):
    from api import apply as apply_api

    item = db.query_one(
        """select pi.id, pi.plan_id from spreeblick.plan_items pi
            where not exists (select 1 from spreeblick.audit_log al
                               where al.plan_item_id = pi.id) limit 1""")
    if item is None:
        pytest.skip("no plan item without audit rows")
    rollback_db("update spreeblick.plan_items set decision = 'approved' where id = %(i)s::uuid",
                {"i": item["id"]})
    rollback_db("""insert into spreeblick.audit_log
                     (plan_item_id, actor, action, payload_before, payload_after,
                      applied_at, reverted_at)
                   values (%(i)s::uuid, 'operator', 'assign_price_list', '{}', '{}',
                           now(), now()),
                          (%(i)s::uuid, 'operator', 'revert', '{}', '{}', now(), null)""",
                {"i": item["id"]})

    pending = apply_api._pending_items(str(item["plan_id"]), [str(item["id"])])

    assert [str(r["id"]) for r in pending] == [str(item["id"])]


def test_deleting_a_plan_undoes_its_changes_and_erases_it(rollback_db):
    from fastapi.testclient import TestClient

    from main import app

    client = TestClient(app)
    item = _item("assign_price_list")
    ids = item["payload"]["date_ids"]
    plan_id = str(db.query_one("select plan_id from spreeblick.plan_items where id = %(i)s::uuid",
                               {"i": item["id"]})["plan_id"])
    before = _dates(ids)
    _apply(item)
    assert _dates(ids) != before

    resp = client.delete(f"/api/plans/{plan_id}")

    assert resp.status_code == 200 and resp.json()["undone"] >= 1
    assert _dates(ids) == before
    assert plan_id not in {p["plan_id"] for p in client.get("/api/plans").json()["plans"]}
    assert client.get("/api/plan", params={"plan_id": plan_id}).status_code == 404
    assert client.delete(f"/api/plans/{plan_id}").status_code == 404
    for table, column in (("plans", "id"), ("plan_items", "plan_id"),
                          ("plan_insights", "plan_id"), ("plan_runs", "plan_id")):
        assert not db.query(f"select 1 from spreeblick.{table} where {column} = %(p)s::uuid",
                            {"p": plan_id}), f"{table} still has rows"
    assert not db.query("select 1 from spreeblick.audit_log where plan_item_id = %(i)s::uuid",
                        {"i": item["id"]})


# --- an undo leaves later edits alone; a stale proposal is refused ------------

CITY = "11111111-1111-1111-1111-111111111101"


def _june_2027_dates(experience_id: str, n: int) -> list[str]:
    return [r["date_id"] for r in db.query(
        """select date_id from spreeblick.history where experience_id = %(e)s::uuid
            and local_date between '2027-06-01' and '2027-06-30'
            order by local_date, slot_time limit %(n)s""", {"e": experience_id, "n": n})]


def _list_id(experience_id: str, kind: str) -> str:
    return str(db.query_one(
        """select id from spreeblick.price_lists
            where experience_id = %(e)s::uuid and kind = %(k)s""",
        {"e": experience_id, "k": kind})["id"])


def test_undoing_a_price_change_leaves_a_departure_edited_since(rollback_db):
    dates = _june_2027_dates(CITY, 3)
    item = {"id": None, "experience_id": CITY, "action_type": "assign_price_list",
            "rule_code": "underpriced", "target_month": "2027-06-01",
            "payload": {"target_kind": "peak", "date_ids": dates}}
    before = _dates(dates)
    out = _apply(item)

    off_peak = _list_id(CITY, "off_peak")
    db.execute("update spreeblick.dates set price_list_id = %(p)s::uuid where id = %(d)s::uuid",
               {"p": off_peak, "d": dates[0]})
    undone = actions.revert_action(out["audit_log_id"], REASON)

    assert undone["dates_restored"] == 2 and undone["dates_changed_since"] == 1
    after = _dates(dates)
    assert str(after[dates[0]][0]) == off_peak
    assert after[dates[1]] == before[dates[1]] and after[dates[2]] == before[dates[2]]


def test_undoing_a_seat_move_leaves_seats_edited_since(rollback_db):
    from rules import candidates
    unex = next(c for c in candidates.build(2027, 6)["candidates"]
                if c["rule_code"] == "unexposed")
    dates = _june_2027_dates(unex["experience_id"], 2)
    item = {"id": None, "experience_id": unex["experience_id"], "action_type": "set_quota",
            "rule_code": "unexposed", "target_month": "2027-06-01",
            "payload": {**unex["payload"], "date_ids": dates}}
    out = _apply(item)
    edited = db.query_one(
        """select id from spreeblick.channel_allocations
            where date_id = %(d)s::uuid order by created_at limit 1""", {"d": dates[0]})["id"]
    db.execute("update spreeblick.channel_allocations set quota_seats = 9 where id = %(i)s::uuid",
               {"i": edited})

    undone = actions.revert_action(out["audit_log_id"], REASON)

    assert undone["allocations_changed_since"] == 1
    assert undone["allocations_removed"] == 2 * len(dates) - 1
    assert db.query_one("select quota_seats from spreeblick.channel_allocations "
                        "where id = %(i)s::uuid", {"i": edited})["quota_seats"] == 9


def test_a_price_proposal_is_stale_once_the_prices_it_assumed_change(rollback_db):
    from api import apply
    from rules import season
    item = {"experience_id": CITY, "payload": {
        "target_kind": "peak", "date_ids": _june_2027_dates(CITY, 1),
        "expected_before": {"price_lists": season.price_lists(CITY, 2027, 6),
                            "prices": season.adult_prices(CITY)}}}
    assert apply._is_stale(item) is None

    db.execute("""update spreeblick.prices set value = 27 where entry_unit = 'ADULT'
                   and price_list_id = %(p)s::uuid""", {"p": _list_id(CITY, "peak")})
    assert "peak EUR 25.00 is now EUR 27.00" in apply._is_stale(item)


def test_a_seat_proposal_is_stale_once_the_allocations_it_assumed_change(rollback_db):
    from api import apply
    from storage import plan_runs
    item = {"experience_id": CITY, "payload": {"expected_before": plan_runs._expected_before(
        {"experience_id": CITY, "action_type": "set_quota"}, 2027, 6)}}
    assert apply._is_stale(item) is None

    db.execute("""update spreeblick.channel_allocations set quota_seats = quota_seats + 1
                   where experience_id = %(e)s::uuid and date_id is null""", {"e": CITY})
    assert "channel seats" in apply._is_stale(item)


def test_the_calendar_shows_applied_changes_and_the_seats_they_leave(rollback_db):
    from api import experiences
    from rules import candidates
    unex = next(c for c in candidates.build(2027, 6)["candidates"]
                if c["rule_code"] == "unexposed")
    eid = unex["experience_id"]
    dates = _june_2027_dates(eid, 1)
    _apply({"id": None, "experience_id": eid, "action_type": "set_quota",
            "rule_code": "unexposed", "target_month": "2027-06-01",
            "payload": {**unex["payload"], "date_ids": dates}})
    _apply({"id": None, "experience_id": eid, "action_type": "assign_price_list",
            "rule_code": "underpriced", "target_month": "2027-06-01",
            "payload": {"target_kind": "peak", "date_ids": dates}})

    rows = {str(r["date_id"]): r for r in experiences.calendar(eid, 6)["planned"]}
    row = rows[dates[0]]
    assert {c["name"]: (c["quota_seats"], c["changed"]) for c in row["channels"]} == {
        "Direct website": (11, True), "Berlin hotel desk": (3, True)}
    whats = {c["what"]: c for c in row["changes"]}
    assert whats["price_list"]["from"] == "standard" and whats["price_list"]["to"] == "peak"
    assert {s["channel"]: (s["from"], s["to"]) for s in whats["channel_seats"]["seats"]} == {
        "Direct website": (14, 11), "Berlin hotel desk": (0, 3)}
    assert all(c["source"] == "you" for c in row["changes"])   # no plan item behind them
    other = next(r for d, r in rows.items() if d != dates[0])
    assert other["changes"] == [] and not any(c["changed"] for c in other["channels"])
