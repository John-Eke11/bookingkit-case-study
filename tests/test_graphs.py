"""Structural properties of the graphs and their schemas. No models, no database."""
import pytest

from engine import review
from graphs import recommend
from graphs.insights import _after_failure
from graphs.schemas import (
    DroppedItem,
    Plan,
    Reading,
    Review,
    SelectedItem,
    Verdict,
)


def _fields(model) -> list[str]:
    return list(model.model_fields)


# --- field order is generation order, so it is a tested property ---------

def test_reasoning_is_declared_first_where_it_must_condition_the_answer():
    assert _fields(Reading)[0] == "reasoning"
    assert _fields(Plan)[0] == "reasoning"
    assert _fields(Review)[0] == "reasoning"


def test_the_grounder_states_its_verdict_first():
    """Measured: 3.2x fewer output tokens, and it changed one case in 28."""
    assert _fields(Verdict)[0] == "passed"


def test_an_item_names_its_candidate_before_describing_it():
    """With reasoning first, Qwen wrote prose and then attached an id to it."""
    assert _fields(SelectedItem)[0] == "candidate_id"
    assert _fields(DroppedItem)[0] == "candidate_id"


# --- no open mappings: strict json_schema returns {} for them ------------

def test_figures_are_a_list_of_named_values_not_a_mapping():
    schema = Reading.model_json_schema()
    figures = schema["properties"]["figures_used"]
    assert figures["type"] == "array"


def test_a_problem_kind_is_a_closed_set():
    """Left free, GLM-5 invented a different label for the same defect each run."""
    from graphs.schemas import Problem

    kinds = Problem.model_json_schema()["properties"]["kind"]
    assert "enum" in kinds
    assert set(kinds["enum"]) == {"unsupported_figure", "goal_as_commitment",
                                  "incoherent", "omission"}


# --- routing is a comparison on state, never a model's choice -----------

def test_a_failed_grounding_retries_while_attempts_remain(monkeypatch):
    monkeypatch.setattr("config.VERIFIER_MAX_RETRIES", 2)
    assert _after_failure({"attempt": 0}) == "read"
    assert _after_failure({"attempt": 1}) == "read"


def test_a_failed_grounding_stops_once_the_bound_is_spent(monkeypatch):
    monkeypatch.setattr("config.VERIFIER_MAX_RETRIES", 2)
    assert _after_failure({"attempt": 2}) == "__end__"


def test_zero_retries_means_one_attempt(monkeypatch):
    monkeypatch.setattr("config.VERIFIER_MAX_RETRIES", 0)
    assert _after_failure({"attempt": 0}) == "__end__"


# --- the deterministic gate is a node, and it gates ---------------------

CANDS = [{"candidate_id": "c1", "experience_id": "E1", "rule_code": "quiet",
          "payload": {}, "evidence": {"fill_rate": 0.3042}}]


def _state(response, round_no=0):
    return {"ctx": {}, "candidates": CANDS, "insights": [],
            "response": response, "round": round_no}


def test_a_clean_plan_reaches_the_reviewer():
    good = {"by_experience": [{"experience_id": "E1", "summary": "s",
                               "selected": [{"candidate_id": "c1",
                                             "reasoning": "fills to 30.42%"}],
                               "dropped": []}]}
    assert recommend._check(_state(good)).goto == "review"


def test_a_plan_failing_a_check_never_reaches_the_reviewer(monkeypatch):
    monkeypatch.setattr("config.MAX_REVIEW_ROUNDS", 1)
    bad = {"by_experience": [{"experience_id": "E1", "summary": "s",
                              "selected": [], "dropped": []}]}
    cmd = recommend._check(_state(bad))
    assert cmd.goto == "plan"
    assert cmd.update["problems"][0]["kind"] == "omission"


def test_rework_stops_at_the_bound_and_says_unresolved(monkeypatch):
    monkeypatch.setattr("config.MAX_REVIEW_ROUNDS", 1)
    bad = {"by_experience": [{"experience_id": "E1", "summary": "s",
                              "selected": [], "dropped": []}]}
    cmd = recommend._check(_state(bad, round_no=1))
    assert cmd.goto == "__end__"
    assert cmd.update["review_status"] == "unresolved"


# --- a candidate in both lists is as wrong as one in neither ------------

def test_a_candidate_in_both_lists_is_caught():
    both = {"by_experience": [{"experience_id": "E1", "summary": "s",
                               "selected": [{"candidate_id": "c1",
                                             "reasoning": "fills to 30.42%"}],
                               "dropped": [{"candidate_id": "c1", "why": "no"}]}]}
    out = review.check(CANDS, both)
    assert not out["ok"]
    assert any(p["what"] == "appears in both selected and dropped"
               for p in out["problems"])


def test_double_counted_is_empty_for_a_normal_plan():
    assert review.double_counted(
        [{"candidate_id": "c1"}], [{"candidate_id": "c2"}]) == []


# --- the graphs are compiled and wired as described ---------------------

def test_both_graphs_compile_with_the_expected_nodes():
    from graphs.insights import GRAPH as insight_graph

    assert {"read", "ground"} <= set(insight_graph.get_graph().nodes)
    assert {"plan", "check", "review"} <= set(recommend.GRAPH.get_graph().nodes)


def test_every_role_has_a_token_budget():
    from graphs import llm

    import config

    assert set(config.MODEL_FOR_ROLE) <= set(llm.MAX_TOKENS)
