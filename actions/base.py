"""What every write action shares: the Action contract, the guardrail re-check, the
ownership check, the audit_log row, and which dates still lie in the future."""
from __future__ import annotations

import datetime as dt
from abc import ABC, abstractmethod
from typing import Any, ClassVar

from core import db
from core.errors import GuardrailRejection, StalePlan
from guardrails import hard_limits


def _assert_owned(rows: list[dict], date_ids: list[str], experience_id: str) -> None:
    """Every date must exist and belong to this experience (§6.2.2)."""
    found = {str(r["id"]) for r in rows}
    missing = sorted(set(map(str, date_ids)) - found)
    if missing:
        raise StalePlan(f"these dates no longer exist: {missing}")
    foreign = sorted({str(r["id"]) for r in rows
                      if str(r["experience_id"]) != str(experience_id)})
    if foreign:
        raise GuardrailRejection("ownership",
                                 f"these dates belong to another experience: {foreign}")


def _guard(item: dict, payload: dict, *, has_bookings: bool = False) -> None:
    """Approval does not bypass a guardrail, and neither does an edit."""
    month = int(str(item["target_month"])[5:7])
    verdict = hard_limits.apply_guardrails(
        {"experience_id": item["experience_id"], "action_type": item["action_type"],
         "payload": payload},
        month, has_bookings=has_bookings)
    if not verdict["ok"]:
        raise GuardrailRejection(verdict["rejected_by"], verdict["explanation"])


def _log(write, *, plan_item_id: str | None, action: str,
         before: Any, after: Any) -> str:
    return write(
        """insert into spreeblick.audit_log
             (plan_item_id, actor, action, payload_before, payload_after, applied_at)
           values (%(i)s::uuid, 'operator', %(a)s, %(b)s::jsonb, %(f)s::jsonb, now())
           returning id""",
        {"i": plan_item_id, "a": action,
         "b": db.json_dumps(before), "f": db.json_dumps(after)},
    )[0]["id"]


class Action(ABC):
    name: ClassVar[str]

    @classmethod
    @abstractmethod
    def from_item(cls, item: dict, reason: str) -> Action:
        """Resolve the item's payload into the rows this action will touch."""

    @abstractmethod
    def apply(self) -> dict:
        """Write the change and its audit_log row in one transaction."""

    @staticmethod
    @abstractmethod
    def undo(write, row: dict) -> dict:
        """Reverse the change recorded in this audit_log row, future dates only."""


def _now() -> dt.datetime:
    """The reference time for 'future'. A function so tests can fix it."""
    return dt.datetime.now(dt.timezone.utc)


def _future_ids(write, date_ids: list[str]) -> list[str]:
    """Bookings already taken at a changed price stand; only future dates are restored."""
    if not date_ids:
        return []
    rows = write(
        """select id from spreeblick.dates
            where id = any(%(d)s::uuid[]) and start_at > %(now)s""",
        {"d": list(date_ids), "now": _now()})
    return [str(r["id"]) for r in rows]

