"""Cases the seeded fixture cannot produce, so passing them is not circular. No models."""
import pytest

from guardrails import hard_limits
from rules import performance, precedence, rollup

pytestmark = pytest.mark.db

CITY = "11111111-1111-1111-1111-111111111101"
SUND = "11111111-1111-1111-1111-111111111102"
ART = "11111111-1111-1111-1111-111111111103"
POTS = "11111111-1111-1111-1111-111111111104"


def _slot(**kw):
    base = {"experience_id": CITY, "experience": "X", "weekday": "Tue",
            "slot_time": "11:00", "fill_rate": 0.60, "n_bookings": 40,
            "peer_mean_fill_rate_within_experience": 0.70,
            "commissioned_share": 0.30, "days_to_sellout": None}
    return {**base, **kw}


def _fire(slot, caution_level="balanced", channels=4):
    eid = slot["experience_id"]
    return performance.evaluate([slot], {(slot["weekday"], slot["slot_time"])},
                          {eid: caution_level}, {eid: channels})


# --- the 0.95 boundary that keeps §5.11 at 6 of 7 -------------------------

def test_underpriced_does_not_fire_just_below_the_threshold():
    out = _fire(_slot(fill_rate=0.9444, days_to_sellout=9.0))
    assert not [c for c in out if c["rule_code"] == "underpriced"]


def test_underpriced_fires_exactly_at_the_threshold():
    out = _fire(_slot(fill_rate=0.95, days_to_sellout=9.0))
    assert [c for c in out if c["rule_code"] == "underpriced"]


def test_underpriced_needs_the_sellout_lead_too():
    """Fill alone is not enough: §5.4 requires both conditions."""
    out = _fire(_slot(fill_rate=0.99, days_to_sellout=6.0))
    assert not [c for c in out if c["rule_code"] == "underpriced"]


# --- unexposed needs both conditions --------------------------------------

def test_unexposed_does_not_fire_on_one_channel_that_fills():
    out = _fire(_slot(experience_id=ART, fill_rate=0.80, n_bookings=46), channels=1)
    assert not [c for c in out if c["rule_code"] == "unexposed"]


def test_unexposed_does_not_fire_on_low_fill_with_many_channels():
    out = _fire(_slot(fill_rate=0.40, n_bookings=46), channels=4)
    assert not [c for c in out if c["rule_code"] == "unexposed"]


def test_unexposed_fires_on_both():
    out = _fire(_slot(experience_id=ART, fill_rate=0.40, n_bookings=46), channels=1)
    assert [c for c in out if c["rule_code"] == "unexposed"]


# --- caution changes which rules fire, in the right direction -------------

def test_conservative_suppresses_a_marginal_quiet_finding():
    """0.6/0.7 = 0.857 never fires; 0.40/0.70 = 0.571 fires at balanced, not conservative."""
    marginal = _slot(fill_rate=0.40, peer_mean_fill_rate_within_experience=0.70)
    assert [c for c in _fire(marginal, "balanced") if c["rule_code"] == "quiet"]
    assert not [c for c in _fire(marginal, "conservative") if c["rule_code"] == "quiet"]


def test_aggressive_admits_a_finding_balanced_rejects():
    near = _slot(fill_rate=0.44, peer_mean_fill_rate_within_experience=0.70)  # ratio 0.629
    assert not [c for c in _fire(near, "balanced") if c["rule_code"] == "quiet"]
    assert [c for c in _fire(near, "aggressive") if c["rule_code"] == "quiet"]


def test_conservative_raises_the_sample_bar():
    thin = _slot(fill_rate=0.30, n_bookings=20)        # 20 >= 15 but < 22.5
    assert [c for c in _fire(thin, "balanced") if c["rule_code"] == "quiet"]
    assert not [c for c in _fire(thin, "conservative") if c["rule_code"] == "quiet"]


# --- Potsdam: unreachable at every caution --------------------------------

@pytest.mark.parametrize("level", ["conservative", "balanced", "aggressive"])
def test_no_potsdam_price_action_is_possible_at_any_caution(level, monkeypatch):
    original = hard_limits._limits
    monkeypatch.setattr(hard_limits, "_limits",
                        lambda e: {**original(e), "caution": level})
    for kind in ("peak", "off_peak"):
        v = hard_limits.apply_guardrails({
            "rule_code": "season_baseline", "experience_id": POTS,
            "action_type": "assign_price_list", "payload": {"target_kind": kind},
            "evidence": {}}, 6)
        assert not v["ok"] and v["rejected_by"] == "max_move_pct"


# --- a month where nothing fires must produce an empty plan ---------------

def test_a_healthy_slot_produces_no_candidates():
    healthy = _slot(fill_rate=0.72, peer_mean_fill_rate_within_experience=0.70,
                    commissioned_share=0.30, days_to_sellout=2.0)
    assert _fire(healthy) == []


def test_rollup_of_nothing_is_nothing():
    assert rollup.promote([], {CITY: 35}) == []


def test_precedence_of_nothing_is_nothing():
    assert precedence.select([]) == ([], [])


