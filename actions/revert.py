"""Undo an applied action from its audit_log row."""
from __future__ import annotations

from actions.base import _log
from actions.registry import ACTIONS
from core import db
from core.errors import GuardrailRejection, StalePlan


def revert_action(audit_log_id: str, reason: str) -> dict:
    """Undo an applied change for future dates only (§6.4). No time limit."""
    row = db.query_one(
        """select id, plan_item_id, action, payload_before, payload_after, reverted_at
             from spreeblick.audit_log where id = %(a)s::uuid""",
        {"a": audit_log_id})
    if row is None:
        raise StalePlan(f"no audit_log row {audit_log_id}")
    if row["reverted_at"] is not None:
        raise GuardrailRejection("already_reverted",
                                 "this action was already reverted")
    if row["action"] == "revert":
        raise GuardrailRejection("not_revertible", "a revert is not itself revertible")

    with db.transaction() as write:
        restored = _restore(write, row)
        write("""update spreeblick.audit_log
                    set reverted_at = now(), revert_reason = %(r)s
                  where id = %(a)s::uuid""",
              {"r": reason, "a": audit_log_id})
        log_id = _log(write, plan_item_id=row["plan_item_id"], action="revert",
                      before=row["payload_after"],
                      after={"restored": restored, "reason": reason,
                             "reverted_audit_log_id": str(audit_log_id)})
    return {"audit_log_id": log_id, **restored}


def _restore(write, row: dict) -> dict:
    action = ACTIONS.get(row["action"])
    if action is None:
        raise GuardrailRejection("not_revertible", f"cannot revert action {row['action']!r}")
    return action.undo(write, row)

