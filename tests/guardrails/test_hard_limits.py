"""Guardrail limits tested at, just inside and just outside each boundary. No database."""
import pytest

from guardrails import hard_limits


def _setup(monkeypatch, *, standard=20.0, target=20.0, floor=10.0, max_move=15.0,
           caution="balanced", min_bookings=20):
    limits = {"floor_price": floor, "max_move_pct": max_move, "caution": caution,
              "excluded_from_automation": False, "operating_months": [6, 7, 8],
              "max_participants": 30}
    prices = {"standard": standard, "peak": target}
    monkeypatch.setattr(hard_limits, "_limits", lambda eid: limits)
    monkeypatch.setattr(hard_limits, "_price",
                        lambda eid, kind: {"adult": prices[kind], "child": None})
    import rules.performance
    monkeypatch.setattr(rules.performance, "thresholds", lambda code: {"min_bookings": min_bookings})


def _price_move(**kw) -> dict:
    return hard_limits.apply_guardrails(
        {"experience_id": "E1", "action_type": "assign_price_list",
         "payload": {"target_kind": "peak"}, **kw}, 6)


# --- 1: floor price -------------------------------------------------------

@pytest.mark.parametrize("target, ok", [(10.01, True), (10.00, True), (9.99, False)])
def test_floor_price_boundary(monkeypatch, target, ok):
    _setup(monkeypatch, standard=10.50, target=target, floor=10.00)
    out = _price_move()
    assert out["ok"] is ok
    if not ok:
        assert out["rejected_by"] == "floor_price"


# --- 2: maximum move, scaled by caution -----------------------------------

@pytest.mark.parametrize("standard, target, max_move, caution, ok", [
    (10.00, 10.10, 1.0, "balanced", True),        # exactly +1%
    (10.00, 10.11, 1.0, "balanced", False),
    (20.00, 23.00, 15.0, "balanced", True),        # exactly +15%
    (20.00, 23.01, 15.0, "balanced", False),
    (20.00, 17.00, 15.0, "balanced", True),        # exactly -15%
    (20.00, 16.99, 15.0, "balanced", False),
    (20.00, 21.00, 10.0, "conservative", True),    # half of 10% is exactly +5%
    (20.00, 21.01, 10.0, "conservative", False),
    (22.00, 25.30, 15.0, "aggressive", True),      # exactly +15%
])
def test_max_move_boundary(monkeypatch, standard, target, max_move, caution, ok):
    _setup(monkeypatch, standard=standard, target=target, floor=1.0,
           max_move=max_move, caution=caution)
    out = _price_move()
    assert out["ok"] is ok, out
    if not ok:
        assert out["rejected_by"] == "max_move_pct"


def test_every_exact_whole_percent_move_is_allowed(monkeypatch):
    """Floating-point error must not turn a move at the limit into one over it."""
    rejected = []
    for cents in range(1000, 6000, 50):
        standard = cents / 100
        for pct in range(1, 30):
            target = round(standard * (1 + pct / 100), 2)
            if round((target / standard - 1) * 100, 6) != pct:
                continue
            _setup(monkeypatch, standard=standard, target=target, floor=1.0,
                   max_move=float(pct))
            if not _price_move()["ok"]:
                rejected.append((standard, target, pct))
    assert rejected == []


# --- 3: sample size -------------------------------------------------------

@pytest.mark.parametrize("n_bookings, ok", [(21, True), (20, True), (19, False)])
def test_min_bookings_boundary(monkeypatch, n_bookings, ok):
    _setup(monkeypatch, min_bookings=20)
    out = hard_limits.apply_guardrails(
        {"experience_id": "E1", "action_type": "set_quota", "rule_code": "dependent",
         "payload": {}, "evidence": {"n_bookings": n_bookings}}, 6)
    assert out["ok"] is ok
    if not ok:
        assert out["rejected_by"] == "min_bookings"


def test_a_rolled_up_finding_is_held_to_its_weakest_slot(monkeypatch):
    _setup(monkeypatch, min_bookings=20)
    out = hard_limits.apply_guardrails(
        {"experience_id": "E1", "action_type": "set_quota", "rule_code": "dependent",
         "payload": {}, "evidence": [{"n_bookings": 40}, {"n_bookings": 19}]}, 6)
    assert out["rejected_by"] == "min_bookings"


# --- 5 and 6: month and exclusion ----------------------------------------

def test_a_month_outside_operating_months_is_refused(monkeypatch):
    _setup(monkeypatch)
    out = hard_limits.apply_guardrails(
        {"experience_id": "E1", "action_type": "set_quota", "payload": {}}, 9)
    assert out["rejected_by"] == "operating_months"
