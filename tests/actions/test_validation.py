"""Write-path validation and refusals."""
import pytest
from fastapi import HTTPException

import actions
from actions import base, quota, revert
from api import feedback as apply_api
from core import db
from core.errors import GuardrailRejection, StalePlan

pytestmark = pytest.mark.db


def _decision(**kw):
    return apply_api.Decision(**{"plan_item_id": "x", "decision": "approve", **kw})


# --- §6.1 decisions ------------------------------------------------------

def test_the_stored_decision_values_match_the_check_constraint():
    allowed = db.query_one(
        """select pg_get_constraintdef(oid) as d from pg_constraint
            where conname = 'plan_items_decision_check'""")["d"]
    for stored in apply_api.DECISION_STORED.values():
        assert f"'{stored}'" in allowed


def test_a_rejection_without_a_reason_code_is_refused():
    with pytest.raises(HTTPException) as e:
        apply_api._validate(_decision(decision="reject"))
    assert e.value.detail["error"] == "reason_required"


def test_a_rejection_with_a_reason_code_is_accepted():
    apply_api._validate(_decision(decision="reject", reason_code="price_too_high"))


def test_a_reason_code_outside_the_fixed_list_is_refused():
    with pytest.raises(HTTPException) as e:
        apply_api._validate(_decision(decision="reject", reason_code="felt_wrong"))
    assert e.value.detail["error"] == "bad_reason_code"


def test_an_edit_without_changes_is_refused():
    with pytest.raises(HTTPException) as e:
        apply_api._validate(_decision(decision="edit", reason_code="price_too_high"))
    assert e.value.detail["error"] == "changes_required"


def test_an_edit_needs_a_reason_and_other_needs_words():
    with pytest.raises(HTTPException) as e:
        apply_api._validate(_decision(decision="edit", changes={"target_kind": "standard"}))
    assert e.value.detail["error"] == "reason_required"
    with pytest.raises(HTTPException) as e:
        apply_api._validate(_decision(decision="reject", reason_code="other", reason_text=" "))
    assert e.value.detail["error"] == "reason_text_required"


def test_an_unknown_decision_verb_is_refused():
    with pytest.raises(HTTPException) as e:
        apply_api._validate(_decision(decision="approved"))
    assert e.value.detail["error"] == "bad_decision"


# --- §6.2.2 ownership ----------------------------------------------------

def test_a_date_that_no_longer_exists_is_a_stale_plan():
    gone = "11111111-2222-3333-4444-555555555555"
    with pytest.raises(StalePlan):
        base._assert_owned([], [gone], "E1")


def test_a_date_belonging_to_another_experience_is_refused():
    rows = [{"id": "d1", "experience_id": "OTHER"}]
    with pytest.raises(GuardrailRejection) as e:
        base._assert_owned(rows, ["d1"], "MINE")
    assert e.value.rejected_by == "ownership"


# --- §6.4 revert refusals ------------------------------------------------

def test_reverting_an_unknown_audit_row_is_a_stale_plan():
    with pytest.raises(StalePlan):
        actions.revert_action("11111111-2222-3333-4444-555555555555", "testing")


def test_a_revert_is_not_itself_revertible():
    row = db.query_one(
        "select id from spreeblick.audit_log where action = 'revert' limit 1")
    if row is None:
        pytest.skip("no revert row to test against")
    with pytest.raises(GuardrailRejection) as e:
        actions.revert_action(str(row["id"]), "testing")
    assert e.value.rejected_by in {"not_revertible", "already_reverted"}


def test_an_unrevertible_action_is_named_not_silently_skipped():
    row = db.query_one(
        """select id, action, payload_before, payload_after from spreeblick.audit_log
            where action = 'settings_change' limit 1""")
    if row is None:
        pytest.skip("no settings_change row seeded")
    with pytest.raises(GuardrailRejection):
        with db.transaction() as write:
            revert._restore(write, row)


# --- quota caps ----------------------------------------------------------

def test_a_cap_pct_resolves_to_commissioned_channels():
    item = db.query_one(
        """select pi.id, pi.experience_id from spreeblick.plan_items pi
            where pi.action_type = 'set_quota' limit 1""")
    if item is None:
        pytest.skip("no set_quota plan item seeded")
    out = quota._allocations(item, {"cap_pct": 0.4})
    assert out and all(a["quota_seats"] >= 0 for a in out)
    assert all({"channel_id", "quota_seats"} <= set(a) for a in out)


def test_a_quota_payload_naming_nothing_is_a_stale_plan():
    with pytest.raises(StalePlan):
        quota._allocations({"experience_id": "E1"}, {})
