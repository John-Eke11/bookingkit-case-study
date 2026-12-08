"""Deterministic planner checks."""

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


def test_a_word_that_is_not_a_count_is_not_a_claim():
    assert output_checks.invented_numerals("two of the slots are the ones to move",
                                           [{"a": 1}]) == []


def test_a_count_in_words_is_checked_like_a_numeral():
    assert output_checks.invented_numerals("sold through only three channels",
                                           [{"channel_count": 1}]) == ["3"]
    assert output_checks.invented_numerals("sold through only one channel",
                                           [{"channel_count": 1}]) == []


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
    """An empty plan is caught."""
    r = _resp([])  # selected nothing, dropped nothing
    out = output_checks.check(CANDS, r)
    assert {p["kind"] for p in out["problems"]} == {"omission"}
    assert len(out["problems"]) == 2


# --- regressions: valid plans that were rejected ------------------------------

def test_payload_figures_are_a_legitimate_source():
    """Payload prices and move_pct may be cited."""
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


# --- season baseline -----------------------------------------------------------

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


# --- missing figures -----------------------------------------------------------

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


# --- plain language ----------------------------------------------------------

def test_a_field_name_in_the_plan_is_caught():
    r = _resp([{"candidate_id": "c1",
                "reasoning": "A fill_rate of 30% against the peer_mean of 70%."}],
              [{"candidate_id": "c2", "why": "It is non-droppable."}])
    problems = [p for p in output_checks.check(CANDS, r)["problems"]
                if p["kind"] == "internal_name"]
    assert [p["candidate_id"] for p in problems] == ["c1", "c2"]
    assert "fill_rate" in problems[0]["what"] and "peer_mean" in problems[0]["what"]


def test_a_field_name_in_a_summary_is_caught():
    r = {"by_experience": [{"experience_id": "E1", "summary": "season_baseline applies",
                            "selected": [], "dropped": []}]}
    assert output_checks.internal_names(r["by_experience"][0]["summary"]) == [
        "season_baseline"]


def test_plain_words_pass():
    assert output_checks.internal_names(
        "Fills to 30% against 70% across the other departures, a well-run slot.") == []


def test_a_figure_may_be_rounded_to_a_whole_number():
    assert output_checks.invented_numerals("a 14% rise from €22 to €25",
                                           [{"move_pct": 13.64, "from": 22.0, "to": 25.0}]) == []


def test_a_wrong_whole_number_is_still_caught():
    assert output_checks.invented_numerals("a 15% rise", [{"move_pct": 13.64}]) == ["15"]


def test_em_dashes_become_commas():
    assert output_checks.without_dashes("Fills to 30% — the others average 70%.") == (
        "Fills to 30%, the others average 70%.")
    assert output_checks.without_dashes("Fills to 30% – low.") == "Fills to 30%, low."


def test_a_range_dash_is_left_alone():
    assert output_checks.without_dashes("fills to 94–98%") == "fills to 94–98%"


def test_a_fall_may_be_rounded_and_stated_without_its_sign():
    assert output_checks.invented_numerals("a 13.6% drop, about 14%",
                                           [{"move_pct": -13.64}]) == []


def test_peer_mean_is_an_internal_name():
    assert output_checks.internal_names("well below the peer mean of 75%") == ["peer mean"]


def test_a_twelve_hour_time_is_a_label_not_a_figure():
    assert output_checks.invented_numerals("The 2 PM and 11:00 am tours", []) == []


def test_a_count_written_as_a_word_cites_a_figure():
    r = _resp([{"candidate_id": "c1", "reasoning": "It is sold through only one channel."}])
    assert not [p for p in output_checks.check(CANDS, r)["problems"]
                if p["kind"] == "no_figure_cited"]


def test_a_half_rounds_up():
    assert output_checks.invented_numerals("a 15% rise", [{"move_pct": 14.5}]) == []
    assert output_checks.invented_numerals("fills to 13%", [{"fill_rate": 0.125}]) == []


def test_a_fall_described_as_a_rise_is_caught():
    assert output_checks.invented_numerals("The price rises 14%.", [{"move_pct": -13.64}]) == [
        "14"]
    assert output_checks.invented_numerals("The price drops 14%.", [{"move_pct": -13.64}]) == []


def test_a_name_people_typed_is_not_internal():
    assert output_checks.internal_names("Sold on get_your_guide only.",
                                        ["get_your_guide"]) == []
    assert output_checks.internal_names("Sold on get_your_guide, low fill_rate.",
                                        ["get_your_guide"]) == ["fill_rate"]


def test_an_experience_title_with_an_underscore_passes_the_plan_check():
    cands = [{**CANDS[0], "experience": "night_walk"}]
    r = _resp([{"candidate_id": "c1", "reasoning": "night_walk fills to 30% against 70%."}])
    assert output_checks.check(cands, r) == {"ok": True, "problems": []}


def test_a_summary_problem_names_the_experience_not_a_candidate():
    r = {"by_experience": [{"experience_id": "E1", "summary": "season_baseline applies",
                            "selected": [{"candidate_id": "c1",
                                          "reasoning": "Fills to 30% against 70%."}],
                            "dropped": [{"candidate_id": "c2", "why": "waits a cycle"}]}]}
    [p] = [p for p in output_checks.check(CANDS, r)["problems"] if p["kind"] == "internal_name"]
    assert p["experience_id"] == "E1" and "candidate_id" not in p


def test_an_em_dash_range_becomes_a_hyphen():
    assert output_checks.without_dashes("fill is 94\u201498%") == "fill is 94-98%"


def test_an_em_dash_at_an_edge_or_beside_punctuation_leaves_no_stray_comma():
    assert output_checks.without_dashes("Fills to 30% \u2014") == "Fills to 30%"
    assert output_checks.without_dashes("\u2014 Fills to 30%") == "Fills to 30%"
    assert output_checks.without_dashes("low. \u2014 The rest") == "low. The rest"
    assert output_checks.without_dashes("low \u2014, fine") == "low, fine"


def test_a_count_of_listed_slots_neither_cites_nor_invents_a_figure():
    assert output_checks.invented_numerals("the two slots", [{"a": 1}]) == []
    r = _resp([{"candidate_id": "c1", "reasoning": "Raise prices on this one tour."}])
    assert "no_figure_cited" in {p["kind"] for p in output_checks.check(CANDS, r)["problems"]}


def test_candidate_reads_as_proposal():
    assert output_checks.plain_text(
        "Candidates: a quota candidate \u2014 and a Candidate to drop.") == (
        "Proposals: a quota proposal, and a Proposal to drop.")


# --- written to her ----------------------------------------------------------

def test_the_reader_is_never_called_the_operator_or_the_owner():
    assert output_checks.third_person("The operator set this; the owner’s cruise.") == [
        "The operator", "the owner’s"]
    assert output_checks.third_person("Your cruise fills to 30%, as you noted.") == []


def test_a_plan_calling_her_the_operator_is_sent_back():
    r = _resp([{"candidate_id": "c1",
                "reasoning": "The operator's Tuesday slot fills to 30% against 70%."}],
              [{"candidate_id": "c2", "why": "the cap waits a cycle"}])
    kinds = [p["kind"] for p in output_checks.check(CANDS, r)["problems"]]
    assert kinds == ["third_person"]


# --- goal notes ------------------------------------------------------------

GOALS = [{"experience_id": "E1", "experience": "Cruise", "goal_revenue_per_seat": 13.43,
          "last_year_revenue_per_seat": 12.55, "change_needed_pct": 7}]


def _with_goal(note):
    r = _resp([{"candidate_id": "c1", "reasoning": "fills to 30%"}],
              [{"candidate_id": "c2", "why": "waits a cycle"}])
    r["by_experience"][0]["goal"] = note
    return r


def test_an_experience_with_a_goal_needs_a_goal_note():
    problems = output_checks.goal_notes(CANDS, _with_goal(""), [], GOALS)
    assert [p["kind"] for p in problems] == ["missing_goal_note"]
    assert output_checks.goal_notes(CANDS, _with_goal(""), [], []) == []


def test_a_goal_note_cites_only_its_goal_and_its_own_proposals():
    good = ("Your goal is €13.43 per available seat, 7% above the €12.55 you made last "
            "year. Off-peak pricing on a slot that fills to 30% is a bet on more bookings.")
    assert output_checks.goal_notes(CANDS, _with_goal(good), [], GOALS) == []
    bad = output_checks.goal_notes(CANDS, _with_goal("Your goal is €14.10, and 87% of "
                                                     "bookings pay commission."), [], GOALS)
    assert bad[0]["kind"] == "unsupported_figure" and "14.10" in bad[0]["what"]
    assert "87" in bad[0]["what"]


def test_an_item_may_cite_its_experiences_goal():
    r = _with_goal("Your goal is €13.43 per available seat.")
    r["by_experience"][0]["selected"][0]["reasoning"] = \
        "Fills to 30%, and your goal asks for 7% more per available seat."
    assert output_checks.check(CANDS, r, [], goals=GOALS)["ok"] is True
