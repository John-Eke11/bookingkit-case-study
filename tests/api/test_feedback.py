"""Her decisions and ratings, kept in order, and the audit log."""
import pytest
from fastapi.testclient import TestClient

from main import app

client = TestClient(app)

CITY = "11111111-1111-1111-1111-111111111101"
DIRECT = "22222222-0000-0000-0000-000000002201"
HOTEL = "22222222-0000-0000-0000-000000002204"


def _id(q, title: str) -> str:
    return str(q("select id from spreeblick.experiences where title = %(t)s", {"t": title})[0]["id"])


@pytest.fixture
def plan(rollback_db):
    """A June 2027 plan with a price, a cap and a seat move, and one piece of analysis."""
    q = rollback_db
    street = _id(q, "Kreuzberg Street-Art Walk")
    plan_id = q("""insert into spreeblick.plans (target_month, baseline_month)
                   values ('2027-06-01', '2026-06-01') returning id""")[0]["id"]

    def item(eid, rule, action, payload):
        return q("""insert into spreeblick.plan_items
                      (plan_id, experience_id, rule_code, action_type, proposed_payload, reasoning)
                    values (%(p)s::uuid, %(e)s::uuid, %(r)s, %(a)s, %(pl)s::jsonb, 'because')
                    returning id""",
                 {"p": plan_id, "e": eid, "r": rule, "a": action,
                  "pl": __import__("json").dumps(payload)})[0]["id"]

    ids = {
        "price": item(CITY, "underpriced", "assign_price_list",
                      {"target_kind": "peak", "slots": [{"weekday": "Sat", "slot_time": "10:00"}]}),
        "cap": item(CITY, "dependent", "set_quota", {"cap_pct": 0.4, "release_days_before": 5}),
        "move": item(street, "unexposed", "set_quota", {
            "from_channel": "Direct website", "add_channel": "Berlin hotel desk", "seats": 3,
            "allocations": [
                {"channel_id": DIRECT, "channel": "Direct website", "quota_seats": 11},
                {"channel_id": HOTEL, "channel": "Berlin hotel desk", "quota_seats": 3}]}),
    }
    ids["insight"] = q("""insert into spreeblick.plan_insights
                            (plan_id, experience_id, metric, values, narrative)
                          values (%(p)s::uuid, %(e)s::uuid, 'fill', '{}'::jsonb, %(n)s)
                          returning id""", {"p": plan_id, "e": CITY,
                                           "n": "Your Saturday 10:00 sells out early. "
                                                "It filled 98%."})[0]["id"]
    return {"plan_id": str(plan_id), **{k: str(v) for k, v in ids.items()}}


def _decide(plan, **decision):
    return client.post("/api/decisions", json={"plan_id": plan["plan_id"], "decisions": [decision]})


def _history(plan, key):
    body = client.get("/api/plan", params={"plan_id": plan["plan_id"]}).json()
    items = [i for e in body["by_experience"] for i in e["items"]]
    return next(i for i in items if i["plan_item_id"] == plan[key])["history"]


@pytest.mark.db
def test_every_decision_that_changes_something_is_kept_in_order(plan):
    assert _decide(plan, plan_item_id=plan["price"], decision="approve").json()["recorded"] == 1
    assert _decide(plan, plan_item_id=plan["price"], decision="approve").json()["recorded"] == 0

    edited = _decide(plan, plan_item_id=plan["price"], decision="edit",
                     changes={"target_kind": "off_peak"}, reason_code="price_too_high",
                     reason_text="Saturdays are for families")
    assert edited.status_code == 200, edited.text
    final = edited.json()["items"][0]["final_payload"]
    assert final["target_kind"] == "off_peak" and final["price_after"] == 19.0

    _decide(plan, plan_item_id=plan["price"], decision="edit", changes={"target_kind": "standard"},
            reason_code="price_too_high")
    _decide(plan, plan_item_id=plan["price"], decision="reject", reason_code="already_handled")

    history = _history(plan, "price")
    assert [(h["kind"], h["reason_code"]) for h in history] == [
        ("approved", None), ("edited", "price_too_high"), ("edited", "price_too_high"),
        ("rejected", "already_handled")]
    assert history[1]["reason_text"] == "Saturdays are for families"
    assert (history[2]["payload_before"]["target_kind"],
            history[2]["payload_after"]["target_kind"]) == ("off_peak", "standard")


@pytest.mark.db
def test_an_edit_is_rebuilt_from_her_changes_and_checked_on_save(plan, rollback_db):
    cap = _decide(plan, plan_item_id=plan["cap"], decision="edit",
                  changes={"cap_pct": 0.5, "release_days_before": 7}, reason_code="more_seats")
    assert cap.json()["items"][0]["final_payload"] == {"cap_pct": 0.5, "release_days_before": 7}
    assert _decide(plan, plan_item_id=plan["cap"], decision="edit", changes={"cap_pct": 0.9},
                   reason_code="more_seats").json()["detail"]["error"] == "bad_change"

    move = _decide(plan, plan_item_id=plan["move"], decision="edit", changes={"seats": 2},
                   reason_code="fewer_seats").json()["items"][0]["final_payload"]
    assert {a["channel"]: a["quota_seats"] for a in move["allocations"]} == {
        "Direct website": 12, "Berlin hotel desk": 2}
    assert _decide(plan, plan_item_id=plan["move"], decision="edit", changes={"seats": 14},
                   reason_code="more_seats").status_code == 400

    rollback_db("update spreeblick.experiences set max_move_pct = 5 where id = %(e)s::uuid",
                {"e": CITY})
    refused = _decide(plan, plan_item_id=plan["price"], decision="edit",
                      changes={"target_kind": "off_peak"}, reason_code="price_too_high")
    assert refused.json()["detail"]["error"] == "edit_not_allowed"
    assert "exceeds" in refused.json()["detail"]["detail"]


@pytest.mark.db
def test_an_applied_item_cant_be_decided_again(plan, rollback_db):
    rollback_db("""insert into spreeblick.audit_log (plan_item_id, actor, action)
                   values (%(i)s::uuid, 'operator', 'assign_price_list')""", {"i": plan["price"]})
    resp = _decide(plan, plan_item_id=plan["price"], decision="reject", reason_code="other",
                   reason_text="changed my mind")
    assert resp.status_code == 409 and resp.json()["detail"]["error"] == "already_applied"


@pytest.mark.db
def test_analysis_is_rated_and_a_thumbs_down_needs_a_reason(plan):
    rate = lambda **kw: client.post("/api/insights/rating",
                                    json={"plan_insight_id": plan["insight"], **kw})
    assert rate(thumbs="up").status_code == 200
    assert rate(thumbs="down").json()["detail"]["error"] == "reason_required"
    assert rate(thumbs="down", reason_code="other").json()["detail"]["error"] == \
        "reason_text_required"
    assert rate(thumbs="down", reason_code="numbers_wrong",
                reason_text="It filled 91%").status_code == 200

    body = client.get("/api/plan", params={"plan_id": plan["plan_id"]}).json()
    insight = next(i for e in body["by_experience"] for i in e["insights"])
    assert insight["thumbs"] == "down"
    assert insight["thumbs_down_reason"] == {"reason_code": "numbers_wrong",
                                             "reason_text": "It filled 91%"}


@pytest.mark.db
def test_the_audit_log_shows_decisions_ratings_and_changes_and_a_deleted_plan_takes_its_own(plan):
    _decide(plan, plan_item_id=plan["move"], decision="reject", reason_code="channel_not_wanted")
    client.post("/api/insights/rating", json={"plan_insight_id": plan["insight"], "thumbs": "up"})
    client.patch("/api/experiences/manage", json={"experience_id": CITY,
                                                  "prices": {"peak": {"adult": 26}}})

    rows = client.get("/api/audit-log").json()["rows"]
    mine = {r["kind"]: r for r in rows if r["plan_id"] == plan["plan_id"]}
    assert mine["rejected"]["summary"] == \
        "You rejected: Move 3 seats from Direct website to Berlin hotel desk"
    assert mine["rejected"]["reason_code"] == "channel_not_wanted"
    assert mine["rejected"]["experience"] == "Kreuzberg Street-Art Walk"
    assert mine["rated_helpful"]["summary"] == \
        "You rated this analysis helpful: Your Saturday 10:00 sells out early"
    prices = next(r for r in rows if r["action"] == "edit_prices")
    assert (prices["kind"], prices["summary"]) == (
        "changed_by_you", "You changed prices: peak adult EUR 25.00 → EUR 26.00")
    assert [r["at"] for r in rows] == sorted((r["at"] for r in rows), reverse=True)

    decisions = client.get("/api/audit-log", params={"group": "decisions"}).json()
    assert {r["kind"] for r in decisions["rows"]} == {"rejected"}
    by_city = client.get("/api/audit-log", params={"experience_id": CITY}).json()["rows"]
    assert {"rated_helpful", "changed_by_you"} <= {r["kind"] for r in by_city}
    assert "rejected" not in {r["kind"] for r in by_city}

    assert client.delete(f"/api/plans/{plan['plan_id']}").status_code == 200
    left = client.get("/api/audit-log").json()["rows"]
    assert not [r for r in left if r["plan_id"] == plan["plan_id"]]
    assert any(r["id"] == prices["id"] for r in left)


@pytest.mark.db
def test_edits_rejections_and_thumbs_downs_export_as_candidate_cases(plan):
    from scripts import export_feedback
    _decide(plan, plan_item_id=plan["price"], decision="approve")
    _decide(plan, plan_item_id=plan["move"], decision="reject", reason_code="channel_not_wanted",
            reason_text="Hotel desk sells to the wrong guests")
    client.post("/api/insights/rating", json={"plan_insight_id": plan["insight"],
                                              "thumbs": "down", "reason_code": "already_knew"})
    cases = [c for c in export_feedback.cases() if c["target_month"].startswith("2027-06")]
    assert [(c["for"], c["kind"], c["reason_code"]) for c in cases] == [
        ("planner_and_reviewer", "rejected", "channel_not_wanted"),
        ("insights_and_grounder", "thumbs_down", "already_knew")]
    assert cases[0]["rule_code"] == "unexposed" and cases[0]["reasoning"] == "because"
