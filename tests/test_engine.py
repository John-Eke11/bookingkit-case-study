"""Pure-function tests for the rules engine. No database, no models."""
import pytest

from engine import caution, precedence, rollup

STORED = {
    "min_fill": 0.95, "max_ratio_to_peer_avg": 0.60, "max_fill": 0.65,
    "min_commissioned_share": 0.60, "min_days_before_sellout": 7, "min_bookings": 15,
}


# --- caution ---------------------------------------------------------------

def test_conservative_tightens_min_and_max_in_opposite_directions():
    c = caution.apply(STORED, "conservative")
    assert c["min_fill"] == pytest.approx(1.1875)
    assert c["min_commissioned_share"] == pytest.approx(0.75)
    assert c["min_days_before_sellout"] == pytest.approx(8.75)
    # A max_* threshold fires at or below, so tightening LOWERS it.
    assert c["max_ratio_to_peer_avg"] == pytest.approx(0.48)
    assert c["max_fill"] == pytest.approx(0.52)


def test_aggressive_loosens_both_families_in_opposite_directions():
    a = caution.apply(STORED, "aggressive")
    assert a["min_fill"] == pytest.approx(0.8075)
    assert a["max_ratio_to_peer_avg"] == pytest.approx(0.60 / 0.85)
    assert a["max_fill"] == pytest.approx(0.65 / 0.85)


def test_a_single_multiplier_would_fail_this():
    """The bug no fixture catches: one factor moves max_* the wrong way."""
    c = caution.apply(STORED, "conservative")
    naive = STORED["max_ratio_to_peer_avg"] * caution.K["conservative"]
    assert c["max_ratio_to_peer_avg"] < STORED["max_ratio_to_peer_avg"] < naive


def test_balanced_is_identity():
    assert caution.apply(STORED, "balanced") == STORED


def test_caution_never_lowers_min_bookings():
    for level in ("conservative", "balanced", "aggressive"):
        assert caution.apply(STORED, level)["min_bookings"] >= STORED["min_bookings"]


def test_caution_touches_no_hard_limit():
    """floor_price and max_move_pct are not adjustable thresholds."""
    assert "floor_price" not in caution.ADJUSTABLE
    assert "max_move_pct" not in caution.ADJUSTABLE
    assert caution.move_share("aggressive") == 1.0  # uses all of a limit, never raises it
    assert caution.move_share("conservative") == 0.5


def test_unknown_caution_is_treated_as_balanced():
    assert caution.apply(STORED, "nonsense") == STORED


# --- precedence ------------------------------------------------------------

def _c(code, eid="E1", wd="Mon", st="19:00"):
    return {"rule_code": code, "experience_id": eid, "experience": "X",
            "weekday": wd, "slot_time": st, "caution": "balanced",
            "action_type": "set_quota", "payload": {}, "evidence": {}}


def test_one_action_per_slot_invisible_lever_wins():
    kept, superseded = precedence.select([_c("underpriced"), _c("dependent")])
    assert len(kept) == 1
    assert kept[0]["rule_code"] == "dependent"
    assert [s["rule_code"] for s in superseded] == ["underpriced"]
    assert superseded[0]["superseded_by"] == "dependent"


def test_full_precedence_order():
    kept, _ = precedence.select([_c(c) for c in ("quiet", "underpriced", "dependent", "unexposed")])
    assert kept[0]["rule_code"] == "unexposed"


def test_different_slots_do_not_contend():
    kept, superseded = precedence.select([_c("quiet", st="10:00"), _c("dependent", st="19:00")])
    assert len(kept) == 2 and superseded == []


# --- rollup ----------------------------------------------------------------

def _f(code, eid, wd):
    return {"rule_code": code, "experience_id": eid, "experience": "X",
            "weekday": wd, "slot_time": "19:00", "caution": "balanced",
            "action_type": "assign_price_list", "payload": {}, "evidence": {"fill_rate": 0.96}}


def test_majority_promotes_to_experience_level():
    findings = [_f("underpriced", "E1", d) for d in ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat")]
    out = rollup.promote(findings, {"E1": 7})
    assert len(out) == 1
    assert out[0]["level"] == "experience"
    assert (out[0]["slots_firing"], out[0]["slots_total"]) == (6, 7)


def test_minority_stays_slot_level():
    out = rollup.promote([_f("quiet", "E1", "Tue")], {"E1": 35})
    assert len(out) == 1 and out[0]["level"] == "slot"


def test_exactly_half_does_not_promote():
    """Majority, not half: 1 of 2 stays slot-level."""
    out = rollup.promote([_f("quiet", "E1", "Tue")], {"E1": 2})
    assert all(o["level"] == "slot" for o in out)
