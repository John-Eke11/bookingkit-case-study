"""Expected findings on the seeded data."""
import pytest

from core import db
from guardrails import hard_limits
from metrics import sales
from rules import performance

pytestmark = pytest.mark.db

CITY = "11111111-1111-1111-1111-111111111101"
SUND = "11111111-1111-1111-1111-111111111102"
ART = "11111111-1111-1111-1111-111111111103"
POTS = "11111111-1111-1111-1111-111111111104"


def _by_rule(items):
    out = {}
    for i in items:
        out.setdefault(i["rule_code"], []).append(i)
    return out


# --- 1: exactly these findings ---------------------------------------------

def test_findings_are_exactly_the_fixture(pipeline):
    fired = {(c["rule_code"], c["experience"]) for c in pipeline["candidates"]}
    assert fired == {
        ("quiet", "Spree City Cruise"),
        ("dependent", "Sundowner Cruise"),
        ("underpriced", "Sundowner Cruise"),
        ("unexposed", "Kreuzberg Street-Art Walk"),
    }


def test_quiet_fires_on_one_slot_only(pipeline):
    q = _by_rule(pipeline["candidates"])["quiet"]
    assert len(q) == 1
    assert (q[0]["weekday"], q[0]["slot_time"]) == ("Tue", "11:00")
    assert q[0]["evidence"]["ratio"] < 0.6


def test_city_cruise_quiet_evidence(pipeline):
    q = _by_rule(pipeline["candidates"])["quiet"][0]["evidence"]
    assert q["fill_rate"] == pytest.approx(0.3042, abs=1e-4)
    assert q["peer_mean"] == pytest.approx(0.7013, abs=1e-4)
    assert q["ratio"] == pytest.approx(0.4338, abs=1e-3)


def test_pooling_by_start_time_would_hide_the_finding():
    """Pooled by start time fill is 0.631; Tue 11:00 alone is 0.304."""
    rows = db.query(
        """with per_date as (
             select h.date_id, h.capacity,
                    sum(b.quantity) filter (
                      where b.status not in ('cancelled','no_show')) as seats
               from spreeblick.history h
               join spreeblick.bookings b on b.date_id = h.date_id
              where h.experience_id = %(e)s::uuid and h.slot_time = '11:00'
                and extract(year from h.local_date) = 2026
                and extract(month from h.local_date) = 6
              group by h.date_id, h.capacity)
           select round(sum(seats)::numeric / sum(capacity), 4) as fill from per_date""",
        {"e": CITY},
    )
    assert float(rows[0]["fill"]) == pytest.approx(0.6313, abs=1e-3)


# --- 2: Potsdam ------------------------------------------------------------

def test_no_performance_rule_fires_on_potsdam(pipeline):
    assert not [c for c in pipeline["candidates"] if c["experience_id"] == POTS]


def test_potsdam_is_quiet_for_data_reasons(pipeline):
    m = [x for x in sales.experience_metrics(2026, 6) if x["experience_id"] == POTS][0]
    assert float(m["fill_rate"]) == pytest.approx(0.6771, abs=1e-4)
    assert float(m["fill_rate"]) < 0.80   # fails dependent
    assert float(m["fill_rate"]) < 0.95   # fails underpriced
    assert m["channel_count"] == 3        # fails unexposed (<=1)


@pytest.mark.parametrize("level", ["conservative", "balanced", "aggressive"])
def test_potsdam_season_candidate_is_rejected_at_every_caution(level, monkeypatch):
    """No Potsdam price action passes at any caution."""
    original = hard_limits._limits

    def patched(eid):
        lim = dict(original(eid))
        lim["caution"] = level
        return lim

    monkeypatch.setattr(hard_limits, "_limits", patched)
    v = hard_limits.apply_guardrails({
        "rule_code": "season_baseline", "experience_id": POTS,
        "action_type": "assign_price_list", "payload": {"target_kind": "peak"},
        "evidence": {}}, 6)
    assert v["ok"] is False
    assert v["rejected_by"] == "max_move_pct"


# --- 3, 4: rules do not fire on thin or healthy data -----------------------

def test_quiet_does_not_fire_below_min_bookings():
    slot = {"experience_id": CITY, "experience": "X", "weekday": "Tue",
            "slot_time": "11:00", "fill_rate": 0.30, "n_bookings": 14,
            "peer_mean_fill_rate_within_experience": 0.70,
            "commissioned_share": 0.3, "days_to_sellout": None}
    out = performance.evaluate([slot], {("Tue", "11:00")}, {CITY: "balanced"}, {CITY: 4})
    assert not [c for c in out if c["rule_code"] == "quiet"]


def test_unexposed_does_not_fire_on_one_channel_that_fills():
    slot = {"experience_id": ART, "experience": "X", "weekday": "Tue",
            "slot_time": "14:00", "fill_rate": 0.80, "n_bookings": 46,
            "peer_mean_fill_rate_within_experience": 0.51,
            "commissioned_share": 0.0, "days_to_sellout": None}
    out = performance.evaluate([slot], {("Tue", "14:00")}, {ART: "balanced"}, {ART: 1})
    assert not [c for c in out if c["rule_code"] == "unexposed"]


# --- 5: guardrail 2 --------------------------------------------------------

def test_city_cruise_off_peak_passes_at_balanced():
    v = hard_limits.apply_guardrails({
        "rule_code": "quiet", "experience_id": CITY, "action_type": "assign_price_list",
        "payload": {"target_kind": "off_peak"}, "evidence": {}}, 6)
    assert v["ok"] and v["action"]["payload"]["move_pct"] == pytest.approx(-13.64, abs=0.01)


def test_city_cruise_off_peak_rejected_at_conservative(monkeypatch):
    original = hard_limits._limits
    monkeypatch.setattr(hard_limits, "_limits",
                        lambda eid: {**original(eid), "caution": "conservative"})
    v = hard_limits.apply_guardrails({
        "rule_code": "quiet", "experience_id": CITY, "action_type": "assign_price_list",
        "payload": {"target_kind": "off_peak"}, "evidence": {}}, 6)
    assert not v["ok"] and v["rejected_by"] == "max_move_pct"


def test_sundowner_peak_needs_the_sixteen_percent_limit(monkeypatch):
    """+15.38% passes at 16% and fails at 15%."""
    original = hard_limits._limits
    assert hard_limits.apply_guardrails({
        "rule_code": "underpriced", "experience_id": SUND,
        "action_type": "assign_price_list", "payload": {"target_kind": "peak"},
        "evidence": {}}, 6)["ok"]

    monkeypatch.setattr(hard_limits, "_limits",
                        lambda eid: {**original(eid), "max_move_pct": 15})
    v = hard_limits.apply_guardrails({
        "rule_code": "underpriced", "experience_id": SUND,
        "action_type": "assign_price_list", "payload": {"target_kind": "peak"},
        "evidence": {}}, 6)
    assert not v["ok"] and v["rejected_by"] == "max_move_pct"


def test_guardrails_reject_an_excluded_experience(monkeypatch):
    original = hard_limits._limits
    monkeypatch.setattr(hard_limits, "_limits",
                        lambda eid: {**original(eid), "excluded_from_automation": True})
    v = hard_limits.apply_guardrails({
        "rule_code": "quiet", "experience_id": CITY, "action_type": "assign_price_list",
        "payload": {"target_kind": "off_peak"}, "evidence": {}}, 6)
    assert not v["ok"] and v["rejected_by"] == "excluded_from_automation"


def test_guardrails_reject_a_month_outside_operating_months():
    v = hard_limits.apply_guardrails({
        "rule_code": "quiet", "experience_id": SUND, "action_type": "assign_price_list",
        "payload": {"target_kind": "off_peak"}, "evidence": {}}, 1)
    assert not v["ok"] and v["rejected_by"] == "operating_months"


def test_move_time_rejected_on_a_date_with_bookings_but_repricing_allowed():
    item = {"rule_code": "quiet", "experience_id": CITY,
            "action_type": "move_time", "payload": {}, "evidence": {}}
    assert hard_limits.apply_guardrails(item, 6, has_bookings=True)["rejected_by"] == "has_bookings"
    reprice = {**item, "action_type": "assign_price_list",
               "payload": {"target_kind": "off_peak"}}
    assert hard_limits.apply_guardrails(reprice, 6, has_bookings=True)["ok"]


# --- 7: the gate -----------------------------------------------------------

def test_gate_returns_exactly_two_rows(pipeline):
    rows = sum(len(g["added"]) + len(g["dropped"]) for g in pipeline["gates"].values())
    assert rows == 2


def test_street_art_thursday_moved(pipeline):
    g = pipeline["gates"]["Kreuzberg Street-Art Walk"]
    assert g["added"] == [{"weekday": "Thu", "slot_time": "11:00"}]
    assert g["dropped"] == [{"weekday": "Thu", "slot_time": "18:00"}]


def test_no_rule_fires_on_a_gated_slot(pipeline):
    gated = {("Thu", "11:00"), ("Thu", "18:00")}
    art = [c for c in pipeline["candidates"] if c["experience_id"] == ART]
    assert art and not [c for c in art if (c["weekday"], c["slot_time"]) in gated]


# --- 7a, 7b: both quota rules use set_quota --------------------------------

def test_quota_rules_share_an_action_type_and_differ_in_payload(pipeline):
    by = _by_rule(pipeline["candidates"])
    dep, unex = by["dependent"][0], by["unexposed"][0]
    assert dep["action_type"] == unex["action_type"] == "set_quota"
    assert {"cap_pct", "release_days_before"} <= dep["payload"].keys()
    assert "cap_pct" not in unex["payload"]
    assert unex["payload"]["add_channel"] == "lowest_commission_unallocated"
    assert unex["payload"]["exclude_integration_depth"] == "partial"


def test_unexposed_target_channel_is_the_hotel_desk_not_viator():
    """Lowest commission among unallocated channels, excluding partial integrations."""
    rows = db.query(
        """select c.name, c.commission_pct, c.integration_depth
             from spreeblick.channels c
            where c.id not in (select channel_id from spreeblick.channel_allocations
                                where experience_id = %(e)s::uuid)
              and c.integration_depth <> 'partial'
            order by c.commission_pct limit 1""",
        {"e": ART},
    )
    assert rows[0]["name"] == "Berlin hotel desk"
    assert float(rows[0]["commission_pct"]) == 15.0


# --- 8: rollup unit --------------------------------------------------------

def test_underpriced_rolls_up_to_six_of_seven(pipeline):
    under = [c for c in pipeline["candidates"] if c["rule_code"] == "underpriced"]
    assert len(under) == 6
    assert pipeline["slot_counts"][SUND] == 7


def test_the_unit_is_the_weekday_slot_not_the_date():
    """Rollup counts slots, not dates."""
    rows = db.query(
        """with bk as (select h.date_id, h.capacity, sum(b.quantity) seats
                         from spreeblick.history h
                         join spreeblick.bookings b on b.date_id = h.date_id
                        where h.experience_id = %(e)s::uuid
                          and extract(year from h.local_date) = 2026
                          and extract(month from h.local_date) = 6
                          and b.status not in ('cancelled','no_show')
                        group by 1, 2)
           select count(*) filter (where seats::numeric / capacity >= 0.95) as hi,
                  count(*) as total from bk""",
        {"e": SUND},
    )
    assert (rows[0]["hi"], rows[0]["total"]) == (18, 30)


# --- precedence on real data -----------------------------------------------

def test_sundowner_keeps_the_cap_and_drops_the_price_rise(pipeline):
    sund = [k for k in pipeline["kept"] if k["experience_id"] == SUND]
    assert {k["rule_code"] for k in sund} == {"dependent"}
    assert all(s["rule_code"] == "underpriced" and s["superseded_by"] == "dependent"
               for s in pipeline["superseded"])


def test_season_baseline_fires_for_every_experience(pipeline):
    assert len(pipeline["season_candidates"]) == 4
    assert {c["payload"]["target_kind"] for c in pipeline["season_candidates"]} == {"peak"}


def test_three_season_actions_survive_and_potsdam_does_not(pipeline):
    verdicts = {c["experience"]: hard_limits.apply_guardrails(c, 6)["ok"]
                for c in pipeline["season_candidates"]}
    assert verdicts["Potsdam Palaces Day Trip"] is False
    assert all(v for k, v in verdicts.items() if k != "Potsdam Palaces Day Trip")


@pytest.mark.db
def test_days_to_sellout_is_never_negative():
    from metrics import sales

    for month in (6, 7, 8):
        for s in sales.slot_metrics(2026, month):
            assert s["days_to_sellout"] is None or s["days_to_sellout"] >= 0


def test_unexposed_on_street_art_moves_three_seats_to_the_hotel_desk():
    """The built candidate names real channels, so it can be applied."""
    from rules import candidates
    unex = [c for c in candidates.build(2027, 6)["candidates"] if c["rule_code"] == "unexposed"]
    assert len(unex) == 1 and unex[0]["experience_id"] == ART
    p = unex[0]["payload"]
    assert (p["from_channel"], p["add_channel"], p["seats"]) == (
        "Direct website", "Berlin hotel desk", 3)
    assert [(a["channel"], a["quota_seats"]) for a in p["allocations"]] == [
        ("Direct website", 11), ("Berlin hotel desk", 3)]
