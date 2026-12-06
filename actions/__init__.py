"""The write actions (§6.2) as commands, one file per action. Deterministic, run only after
approval, never by a model.

Each action is one class holding both halves of a change:

    from_item  resolve a plan item's payload into concrete rows, or raise StalePlan
    apply      re-run the guardrails, check ownership, write, and record an audit_log row
               in the same transaction
    undo       reverse that change for future dates, using only what apply recorded

`undo` reads the audit_log row, not the plan item or the table's current contents, so it
reverses exactly the rows its own apply wrote and leaves every other change alone.
"""
from actions.registry import ACTIONS, command_for
from actions.revert import revert_action

__all__ = ["ACTIONS", "command_for", "revert_action"]
