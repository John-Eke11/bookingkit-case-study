"""Deterministic planner checks. No model, no database."""
import pytest

from guardrails import output_checks

CANDS = [
    {"candidate_id": "c1", "experience_id": "E1", "rule_code": "quiet",
     "payload": {"target_kind": "off_peak"},
     "evidence": {"fill_rate": 0.3042, "peer_mean": 0.7013, "ratio": 0.4338,
                  "n_bookings": 42}},
    {"candidate_id": "c2", "experience_id": "E2", "rule_code": "dependent",
     "payload": {"cap_pct": 0.4, "release_days_before": 5},
     "evidence": {"commissioned_share": 0.8741, "fill_rate": 0.9602, "n_bookings": 66}},
]


def _resp(selected, dropped=()):
    return {"by_experience": [{"experience_id": "E1", "summary": "s",
                               "selected": list(selected), "dropped": list(dropped)}]}


# --- completeness ----------------------------------------------------------

def test_every_candidate_must_be_accounted_for():
    r = _resp([{"candidate_id": "c1", "reasoning": "fills to 30%"}])
    assert output_checks.completeness(CANDS, *_split(r)) == ["c2"]


def _split(resp):
    sel = [s for e in resp["by_experience"] for s in e["selected"]]
    drop = [d for e in resp["by_experience"] for d in e["dropped"]]
    return sel, drop


def test_dropped_counts_as_accounted_for():
    r = _resp([{"candidate_id": "c1", "reasoning": "fills to 30%"}],
              [{"candidate_id": "c2", "why": "waits a cycle"}])
    assert output_checks.completeness(CANDS, *_split(r)) == []


def test_omission_surfaces_through_check():
    out = output_checks.check(CANDS, _resp([{"candidate_id": "c1", "reasoning": "30%"}]))
    assert not out["ok"]
    assert [p["kind"] for p in out["problems"]] == ["omission"]


# --- invented actions ------------------------------------------------------

def test_a_selected_id_that_was_never_offered_is_caught():
    r = _resp([{"candidate_id": "c1", "reasoning": "30%"},
               {"candidate_id": "c9", "reasoning": "invented"}],
              [{"candidate_id": "c2", "why": "no"}])
    out = output_checks.check(CANDS, r)
    assert {"invented_action"} <= {p["kind"] for p in out["problems"]}


def test_an_altered_payload_is_caught():
    r = _resp([{"candidate_id": "c1", "reasoning": "30%",
                "payload": {"target_kind": "peak"}}],
              [{"candidate_id": "c2", "why": "no"}])
    out = output_checks.check(CANDS, r)
    bad = [p for p in out["problems"] if p["kind"] == "altered_payload"]
    assert bad and bad[0]["returned"] == {"target_kind": "peak"}


def test_an_unchanged_payload_passes():
    r = _resp([{"candidate_id": "c1", "reasoning": "30%",
                "payload": {"target_kind": "off_peak"}}],
              [{"candidate_id": "c2", "why": "no"}])
    assert output_checks.check(CANDS, r)["ok"]


# --- invented numerals -----------------------------------------------------

def test_a_ratio_may_be_stated_as_a_percentage():
    assert output_checks.invented_numerals("fills to 30% against 70%",
                                    [{"fill_rate": 0.3042, "peer_mean": 0.7013}]) == []


def test_an_exact_figure_passes():
    assert output_checks.invented_numerals("ratio of 0.4338 across 42 bookings",
                                    [{"ratio": 0.4338, "n_bookings": 42}]) == []


def test_a_figure_from_nowhere_is_caught():
    bad = output_checks.invented_numerals("fills to 30%, down from 55% last year",
                                   [{"fill_rate": 0.3042}])
    assert bad == ["55"]


def test_a_decimal_slip_is_caught():
    assert output_checks.invented_numerals("RevPAS is 1.34", [{"revpas": 13.43}]) == ["1.34"]


def test_word_numbers_are_not_treated_as_claims():
    assert output_checks.invented_numerals("two of the seven departures", [{"a": 1}]) == []


def test_unsupported_figure_surfaces_through_check():
    r = _resp([{"candidate_id": "c1", "reasoning": "fills to 30%, down from 55%"}],
              [{"candidate_id": "c2", "why": "no"}])
    out = output_checks.check(CANDS, r)
    bad = [p for p in out["problems"] if p["kind"] == "unsupported_figure"]
    assert bad and "55" in bad[0]["what"]


# --- the clean case --------------------------------------------------------

def test_a_well_formed_response_passes_every_check():
    r = {"by_experience": [
        {"experience_id": "E1", "summary": "one slot is quiet",
         "selected": [{"candidate_id": "c1",
                       "reasoning": "Fills to 30% against 70% across the other departures."}],
         "dropped": []},
        {"experience_id": "E2", "summary": "healthy",
         "selected": [],
         "dropped": [{"candidate_id": "c2", "why": "the cap waits a cycle"}]},
    ]}
    assert output_checks.check(CANDS, r) == {"ok": True, "problems": []}


def test_a_model_cannot_be_asked_to_notice_an_absence():
    """The reason completeness runs before the reviewer, not inside it."""
    r = _resp([])  # selected nothing, dropped nothing
    out = output_checks.check(CANDS, r)
    assert {p["kind"] for p in out["problems"]} == {"omission"}
    assert len(out["problems"]) == 2


# --- regressions from the first real planner trace -------------------------
# Every case below was a false positive that rejected a valid plan.

def test_payload_figures_are_a_legitimate_source():
    """Prices and move_pct are computed by the guardrails, not invented by the planner."""
    cands = [{"candidate_id": "p1", "experience_id": "E1", "rule_code": "season_baseline",
              "payload": {"target_kind": "peak", "price_before": 19.0,
                          "price_after": 22.0, "move_pct": 15.79},
              "evidence": {"band": "high"}}]
    r = _resp([{"candidate_id": "p1",
                "reasoning": "High season moves this from EUR 19 to EUR 22, +15.79%."}])
    assert output_checks.check(cands, r)["ok"]


def test_a_slot_time_is_a_label_not_two_numerals():
    assert output_checks.invented_numerals("the Tuesday 14:00 slot", [{"fill_rate": 0.5}]) == []


def test_a_percentage_to_two_decimals_is_the_same_figure():
    assert output_checks.invented_numerals("fills to 30.42% against 70.13%",
                                    [{"fill_rate": 0.3042, "peer_mean": 0.7013}]) == []


def test_an_insight_for_the_same_experience_is_a_source():
    cands = [{"candidate_id": "u1", "experience_id": "E1", "rule_code": "unexposed",
              "payload": {}, "evidence": {"channel_count": 1}}]
    insights = [{"experience_id": "E1", "grounded": True,
                 "figures_used": {"sat_fill": 0.50, "tue_fill": 0.5143}}]
    r = _resp([{"candidate_id": "u1",
                "reasoning": "The two slots fill to 50% and 51.43% on one channel."}])
    assert output_checks.check(cands, r, insights)["ok"]


def test_an_insight_for_a_different_experience_is_not_a_source():
    cands = [{"candidate_id": "u1", "experience_id": "E1", "rule_code": "unexposed",
              "payload": {}, "evidence": {"channel_count": 1}}]
    insights = [{"experience_id": "E2", "grounded": True,
                 "figures_used": {"other_fill": 0.9602}}]
    r = _resp([{"candidate_id": "u1", "reasoning": "This fills to 96%."}])
    out = output_checks.check(cands, r, insights)
    assert not out["ok"]
    assert out["problems"][0]["kind"] == "unsupported_figure"


def test_an_ungrounded_insight_is_not_a_source():
    cands = [{"candidate_id": "u1", "experience_id": "E1", "rule_code": "unexposed",
              "payload": {}, "evidence": {"channel_count": 1}}]
    insights = [{"experience_id": "E1", "grounded": False,
                 "figures_used": {"sat_fill": 0.50}}]
    r = _resp([{"candidate_id": "u1", "reasoning": "This fills to 50%."}])
    assert not output_checks.check(cands, r, insights)["ok"]


# --- the season baseline is the operator's policy, not the planner's call ---

SEASON_CANDS = [
    {"candidate_id": "s1", "experience_id": "E1", "rule_code": "season_baseline",
     "payload": {"target_kind": "peak", "price_before": 22.0, "price_after": 25.0,
                 "move_pct": 13.64},
     "evidence": {"band": "high", "slots_covered": 34}},
]


def test_dropping_a_season_baseline_is_rejected():
    r = _resp([], [{"candidate_id": "s1", "why": "too broad an increase"}])
    out = output_checks.check(SEASON_CANDS, r)
    assert not out["ok"]
    assert out["problems"][0]["kind"] == "dropped_non_discretionary"


def test_selecting_a_season_baseline_passes():
    r = _resp([{"candidate_id": "s1",
                "reasoning": "High season moves this from EUR 22 to EUR 25, +13.64%."}])
    assert output_checks.check(SEASON_CANDS, r)["ok"]


def test_a_discretionary_candidate_may_still_be_dropped():
    cands = SEASON_CANDS + [
        {"candidate_id": "q1", "experience_id": "E1", "rule_code": "quiet",
         "payload": {"target_kind": "off_peak"}, "evidence": {"fill_rate": 0.3042}}]
    r = _resp([{"candidate_id": "s1", "reasoning": "High season, EUR 22 to EUR 25."}],
              [{"candidate_id": "q1", "why": "the season rise supersedes it this cycle"}])
    assert output_checks.check(cands, r)["ok"]


# --- omission: the checks that ask what is absent, not what is wrong ---

C2_DROPPED = [{"candidate_id": "c2", "why": "waits a cycle"}]


def _kinds(out):
    return {p["kind"] for p in out["problems"]}


def test_reasoning_with_no_figure_is_rejected():
    r = _resp([{"candidate_id": "c1", "reasoning": "This slot underperforms its peers."}],
              C2_DROPPED)
    assert _kinds(output_checks.check(CANDS, r)) == {"no_figure_cited"}


def test_a_clock_time_alone_is_not_a_figure():
    r = _resp([{"candidate_id": "c1",
                "reasoning": "The 14:00 departure is the one to move."}], C2_DROPPED)
    assert _kinds(output_checks.check(CANDS, r)) == {"no_figure_cited"}


def test_a_selection_with_no_reasoning_is_rejected():
    r = _resp([{"candidate_id": "c1", "reasoning": "   "}], C2_DROPPED)
    assert _kinds(output_checks.check(CANDS, r)) == {"unjustified", "no_figure_cited"}


def test_a_drop_with_no_reason_is_rejected():
    r = _resp([{"candidate_id": "c1", "reasoning": "fills to 30%"}],
              [{"candidate_id": "c2", "why": ""}])
    out = output_checks.check(CANDS, r)
    assert any(p["kind"] == "unjustified" and p["list"] == "dropped"
               for p in out["problems"])


def test_a_figure_bearing_reasoning_still_passes():
    r = _resp([{"candidate_id": "c1", "reasoning": "This fills to 30%."}], C2_DROPPED)
    assert output_checks.check(CANDS, r)["ok"]
