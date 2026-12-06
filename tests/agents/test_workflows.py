"""Structural properties of the graphs and their schemas.

Model calls are replaced with stubs, so these test routing, failure handling and what
reaches each judge -- not model wording. Only the CHECK-constraint test touches the database.
"""
import botocore.exceptions
import pytest
from langgraph.graph import END
from pydantic import ValidationError

from agents import insights_workflow, models, recommend_workflow
from agents.schemas import (
    DroppedItem,
    Figure,
    Plan,
    Problem,
    Reading,
    Review,
    SelectedItem,
    Verdict,
)
from guardrails import output_checks

THROTTLED = botocore.exceptions.ClientError(
    {"Error": {"Code": "ThrottlingException", "Message": "slow down"}}, "Converse")


def _fields(model) -> list[str]:
    return list(model.model_fields)


def _stub(monkeypatch, fn):
    """Replace every model call with `fn(role, schema, messages)`."""
    monkeypatch.setattr(models, "invoke", lambda role, schema, messages, **kw:
                        fn(role, schema, messages))


def _parse_error():
    try:
        Verdict.model_validate({})
    except ValidationError as e:
        return e


# --- field order is generation order, so it is a tested property ---------

def test_reasoning_is_declared_first_where_it_must_condition_the_answer():
    assert _fields(Reading)[0] == "reasoning"
    assert _fields(Plan)[0] == "reasoning"
    assert _fields(Review)[0] == "reasoning"


def test_the_grounder_states_its_verdict_first():
    """28/28 either way on the eval, at a third of the output tokens and half the latency."""
    assert _fields(Verdict)[0] == "passed"


def test_an_item_names_its_candidate_before_describing_it():
    """With reasoning first, Qwen wrote prose and then attached an id to it."""
    assert _fields(SelectedItem)[0] == "candidate_id"
    assert _fields(DroppedItem)[0] == "candidate_id"


def test_figures_are_a_list_of_named_values_not_a_mapping():
    """Strict json_schema returns {} for an open mapping."""
    assert Reading.model_json_schema()["properties"]["figures_used"]["type"] == "array"


def test_a_problem_kind_is_a_closed_set():
    """Left free, GLM-5 invented a different label for the same defect each run."""
    kinds = Problem.model_json_schema()["properties"]["kind"]["enum"]
    assert set(kinds) == {"unsupported_figure", "goal_as_commitment", "incoherent",
                          "promised_outcome", "omission"}


# --- insights: each failure class has exactly one response --------------

def _bundle(**kw):
    return {"experience_id": "E1", "experience": "Cruise", "metric": "fill_vs_peer",
            "figures": [{"fill_rate": 0.3042}], "extra": {},
            "sources": [{"fill_rate": 0.3042, "peer_mean": 0.7013}],
            "attempt": 0, "feedback": None, "error": None, "grounded": False,
            "run_id": None, **kw}


def test_retries_while_attempts_remain_and_stops_at_the_bound(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 2)
    assert insights_workflow._retry_or_stop({"attempt": 0}).goto == "read"
    assert insights_workflow._retry_or_stop({"attempt": 1}).goto == "read"
    assert insights_workflow._retry_or_stop({"attempt": 2}).goto == END


def test_zero_retries_means_one_attempt(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 0)
    assert insights_workflow._retry_or_stop({"attempt": 0}).goto == END


def test_an_api_error_stops_without_reaching_the_reader_as_feedback(monkeypatch):
    def boom(role, schema, messages):
        raise THROTTLED
    _stub(monkeypatch, boom)
    cmd = insights_workflow._read(_bundle())
    assert cmd.goto == END
    assert "ThrottlingException" in cmd.update["error"]
    assert "feedback" not in cmd.update


def test_a_malformed_response_is_retried_with_a_format_note_only(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 2)
    err = _parse_error()

    def bad(role, schema, messages):
        raise err
    _stub(monkeypatch, bad)
    cmd = insights_workflow._read(_bundle())
    assert cmd.goto == "read"
    assert cmd.update["feedback"] == insights_workflow.FORMAT_FEEDBACK


def test_a_claimed_figure_outside_the_bundle_is_caught_without_a_model(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 2)
    _stub(monkeypatch, lambda *a: pytest.fail("check must not call a model"))
    state = _bundle(figures_used=[Figure(name="fill_rate", value=0.45)])
    cmd = insights_workflow._check(state)
    assert cmd.goto == "read"
    assert "0.45" in cmd.update["feedback"]


def test_claimed_figures_from_the_bundle_go_on_to_the_grounder():
    state = _bundle(figures_used=[Figure(name="fill_rate", value=0.3042),
                                  Figure(name="peer_mean", value=0.7013)])
    assert insights_workflow._check(state).goto == "ground"


def test_the_grounder_sees_the_narrative_and_sources_only(monkeypatch):
    seen = {}

    def capture(role, schema, messages):
        seen["user"] = messages[-1][1]
        return Verdict(passed=True)
    _stub(monkeypatch, capture)
    state = _bundle(reading="Fills to 30%.", reasoning="SCRATCHPAD",
                    figures_used=[Figure(name="fill_rate", value=0.3042)])
    assert insights_workflow._ground(state).goto == END
    assert "SCRATCHPAD" not in seen["user"]
    assert "FIGURES_CLAIMED" not in seen["user"]
    assert "NARRATIVE" in seen["user"] and "SOURCE_VALUES" in seen["user"]


def test_a_rejection_feeds_back_the_offending_phrase_and_reason(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 2)
    _stub(monkeypatch, lambda *a: Verdict(passed=False, offending="nearly half",
                                          why="0.3042 is about a third"))
    cmd = insights_workflow._ground(_bundle(reading="Nearly half."))
    assert cmd.goto == "read"
    assert '"nearly half"' in cmd.update["feedback"]


# --- recommend: statuses, the gate, and what the judge sees -------------

CANDS = [{"candidate_id": "c1", "experience_id": "E1", "rule_code": "quiet",
          "payload": {}, "evidence": {"fill_rate": 0.3042}}]
GOOD = {"reasoning": "SCRATCHPAD",
        "by_experience": [{"experience_id": "E1", "summary": "s",
                           "selected": [{"candidate_id": "c1",
                                         "reasoning": "fills to 30.42%"}],
                           "dropped": []}]}
EMPTY = {"reasoning": "x", "by_experience": [{"experience_id": "E1", "summary": "s",
                                              "selected": [], "dropped": []}]}
CTX = {"CANDIDATES": [], "INSIGHTS": [], "GOALS": [], "SEASON": {}}


def _plan_state(response=None, round_no=0, problems=()):
    return {"ctx": CTX, "candidates": CANDS, "insights": [], "response": response,
            "round": round_no, "feedback": None, "problems": list(problems),
            "review_status": "skipped", "run_id": None}


@pytest.mark.db
def test_every_final_status_is_one_the_database_accepts():
    from core import db

    check = db.query_one(
        """select pg_get_constraintdef(oid) as d from pg_constraint
            where conrelid = 'spreeblick.plan_runs'::regclass
              and pg_get_constraintdef(oid) like '%%review_status%%'""")["d"]
    for status in recommend_workflow.FINAL_STATUSES:
        assert f"'{status}'" in check


def test_a_clean_plan_reaches_the_reviewer():
    assert recommend_workflow._check(_plan_state(GOOD)).goto == "review"


def test_a_plan_failing_a_check_never_reaches_the_reviewer(monkeypatch):
    monkeypatch.setattr("core.config.MAX_REVIEW_ROUNDS", 1)
    cmd = recommend_workflow._check(_plan_state(EMPTY))
    assert cmd.goto == "plan"
    assert cmd.update["problems"][0]["kind"] == "omission"


def test_rework_stops_at_the_bound_and_says_unresolved(monkeypatch):
    monkeypatch.setattr("core.config.MAX_REVIEW_ROUNDS", 1)
    cmd = recommend_workflow._check(_plan_state(EMPTY, round_no=1))
    assert cmd.goto == END
    assert cmd.update["review_status"] == "unresolved"


def test_a_first_plan_that_cannot_be_produced_fails_the_run(monkeypatch):
    def boom(role, schema, messages):
        raise THROTTLED
    _stub(monkeypatch, boom)
    with pytest.raises(botocore.exceptions.ClientError):
        recommend_workflow._plan(_plan_state())


def test_a_failed_rework_keeps_the_last_plan_as_unresolved(monkeypatch):
    def boom(role, schema, messages):
        raise THROTTLED
    _stub(monkeypatch, boom)
    state = {**_plan_state(GOOD, round_no=1, problems=[{"kind": "omission"}]),
             "feedback": [{"kind": "omission"}]}
    cmd = recommend_workflow._plan(state)
    assert cmd.goto == END
    assert cmd.update["review_status"] == "unresolved"
    assert [p["kind"] for p in cmd.update["problems"]] == ["omission", "planner_error"]


def test_a_rework_shows_the_planner_its_previous_plan(monkeypatch):
    seen = {}

    def capture(role, schema, messages):
        seen["user"] = messages[-1][1]
        return Plan.model_validate(GOOD)
    _stub(monkeypatch, capture)
    state = {**_plan_state(GOOD, round_no=1), "feedback": [{"kind": "omission",
                                                            "what": "c2 missing"}]}
    recommend_workflow._plan(state)
    assert "previous plan" in seen["user"] and "fills to 30.42%" in seen["user"]
    assert "c2 missing" in seen["user"]
    assert "SCRATCHPAD" not in seen["user"]


def test_the_reviewer_never_sees_the_planners_scratchpad(monkeypatch):
    seen = {}

    def capture(role, schema, messages):
        seen["user"] = messages[-1][1]
        return Review(reasoning="r", passed=True)
    _stub(monkeypatch, capture)
    assert recommend_workflow._review(_plan_state(GOOD)).goto == END
    assert "SCRATCHPAD" not in seen["user"]
    assert "fills to 30.42%" in seen["user"]


def test_a_pass_that_lists_problems_is_treated_as_a_fail(monkeypatch):
    monkeypatch.setattr("core.config.MAX_REVIEW_ROUNDS", 1)
    problem = Problem(plan_item_id="c1", kind="promised_outcome",
                      what="will fill", fix="drop the promise")
    _stub(monkeypatch, lambda *a: Review(reasoning="r", passed=True, problems=[problem]))
    cmd = recommend_workflow._review(_plan_state(GOOD))
    assert cmd.goto == "plan"


def test_a_fail_naming_no_problem_does_not_spend_a_rework_round(monkeypatch):
    _stub(monkeypatch, lambda *a: Review(reasoning="r", passed=False, problems=[]))
    cmd = recommend_workflow._review(_plan_state(GOOD))
    assert cmd.goto == END
    assert cmd.update["review_status"] == "unresolved"


def test_a_reviewer_that_cannot_answer_is_a_skipped_gate_not_a_pass(monkeypatch):
    def boom(role, schema, messages):
        raise THROTTLED
    _stub(monkeypatch, boom)
    cmd = recommend_workflow._review(_plan_state(GOOD))
    assert cmd.update["review_status"] == "skipped"


# --- the deterministic checks the graph relies on ----------------------

def test_a_candidate_in_both_lists_is_caught():
    both = {"by_experience": [{"experience_id": "E1", "summary": "s",
                               "selected": [{"candidate_id": "c1",
                                             "reasoning": "fills to 30.42%"}],
                               "dropped": [{"candidate_id": "c1", "why": "no"}]}]}
    out = output_checks.check(CANDS, both)
    assert any(p["what"] == "appears in both selected and dropped"
               for p in out["problems"])


# --- wiring ------------------------------------------------------------

def test_both_graphs_compile_with_the_expected_nodes():
    assert {"read", "check", "ground"} <= set(insights_workflow.GRAPH.get_graph().nodes)
    assert {"plan", "check", "review"} <= set(recommend_workflow.GRAPH.get_graph().nodes)


def test_every_role_has_a_token_budget():
    from core import config

    assert set(config.MODEL_FOR_ROLE) <= set(models.MAX_TOKENS)


def test_one_client_serves_every_call_to_the_same_binding():
    a = models._runnable("m", "reader", Reading, False)
    b = models._runnable("m", "reader", Reading, False)
    assert a is b


# --- the run's retry budget and quality -----------------------------------

def test_a_retry_is_refused_once_the_run_budget_is_spent(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 2)
    budget = insights_workflow.RetryBudget(1)
    assert insights_workflow._retry_or_stop({"attempt": 0, "budget": budget}).goto == "read"
    stopped = insights_workflow._retry_or_stop({"attempt": 0, "budget": budget})
    assert stopped.goto == END
    assert "budget" in stopped.update["error"]
    assert (budget.spent, budget.refused) == (1, 1)


def test_the_per_bundle_bound_applies_before_the_budget(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 0)
    budget = insights_workflow.RetryBudget(5)
    assert insights_workflow._retry_or_stop({"attempt": 0, "budget": budget}).goto == END
    assert budget.spent == 0


def test_the_budget_is_shared_safely_across_threads():
    from concurrent.futures import ThreadPoolExecutor

    budget = insights_workflow.RetryBudget(8)
    with ThreadPoolExecutor(16) as pool:
        granted = sum(pool.map(lambda _: budget.take(), range(100)))
    assert (granted, budget.spent, budget.refused) == (8, 8, 92)


def test_the_fan_out_stops_retrying_when_the_budget_runs_out(monkeypatch):
    monkeypatch.setattr("core.config.VERIFIER_MAX_RETRIES", 2)
    calls = []

    def reader_always_wrong(role, schema, messages, **kw):
        calls.append(role)
        if role == "reader":
            return Reading(reasoning="r", figures_used=[{"name": "x", "value": 0.5}],
                           reading="Fill is 50%.")
        raise AssertionError("an invented figure never reaches the grounder")

    _stub(monkeypatch, reader_always_wrong)
    budget = insights_workflow.RetryBudget(3)
    states = [_bundle(budget=budget) for _ in range(4)]
    finals = [insights_workflow._run_one(st) for st in states]

    assert budget.spent == 3
    assert len(calls) == 4 + 3
    assert not any(f["grounded"] for f in finals)


@pytest.mark.parametrize("grounded, total, degraded", [(12, 16, False), (11, 16, True)])
def test_a_run_below_the_grounding_floor_is_degraded(monkeypatch, grounded, total, degraded):
    monkeypatch.setattr("core.config.MIN_GROUNDED_SHARE", 0.75)
    ins = [{"grounded": i < grounded} for i in range(total)]
    q = insights_workflow.quality(ins, insights_workflow.RetryBudget(8))
    assert q["degraded"] is degraded
    assert q["insights_grounded"] == grounded


def test_a_run_that_ran_out_of_retries_is_degraded():
    budget = insights_workflow.RetryBudget(0)
    budget.take()
    q = insights_workflow.quality([{"grounded": True}], budget)
    assert q["degraded"] is True
    assert "budget" in q["reasons"][0]
