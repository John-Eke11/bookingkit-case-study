"""move_time: move a departure to a new start time."""
from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from actions.base import Action, _assert_owned, _future_ids, _guard, _log
from core import db
from core.errors import GuardrailRejection, StalePlan


@dataclass(frozen=True)
class MoveTime(Action):
    """Move one departure that has no bookings."""

    name: ClassVar[str] = "move_time"
    item: dict
    date_id: str
    new_start_at: str
    reason: str

    @classmethod
    def from_item(cls, item: dict, reason: str) -> MoveTime:
        payload = item["payload"] or {}
        date_ids = payload.get("date_ids") or []
        if not date_ids:
            raise StalePlan("no dates on this item")
        if not payload.get("new_start_at"):
            raise StalePlan("no new_start_at on this item")
        return cls(item, str(date_ids[0]), payload["new_start_at"], reason)

    def apply(self) -> dict:
        item = self.item
        booked = db.query_one(
            """select count(*) as n from spreeblick.bookings
                where date_id = %(d)s::uuid and status = 'confirmed'""",
            {"d": self.date_id})
        _guard(item, item["payload"], has_bookings=bool(booked and booked["n"]))

        with db.transaction() as write:
            rows = write(
                """select id, experience_id, start_at from spreeblick.dates
                    where id = %(d)s::uuid for update""", {"d": self.date_id})
            _assert_owned(rows, [self.date_id], item["experience_id"])

            before = {"date_id": self.date_id, "start_at": str(rows[0]["start_at"])}
            write("""update spreeblick.dates set start_at = %(s)s::timestamptz
                      where id = %(d)s::uuid""",
                  {"s": self.new_start_at, "d": self.date_id})

            log_id = _log(write, plan_item_id=item["id"], action=self.name,
                          before=before,
                          after={"date_id": self.date_id, "start_at": self.new_start_at,
                                 "reason": self.reason})
        return {"audit_log_id": log_id}

    @staticmethod
    def undo(write, row: dict) -> dict:
        before = row["payload_before"] or {}
        date_id = before.get("date_id")
        if not date_id:
            raise GuardrailRejection(
                "not_revertible",
                "this move predates logging which departure it moved; revert it by hand")
        moved_to = (row["payload_after"] or {}).get("start_at")
        future = _future_ids(write, [date_id])
        restored_ids = []
        for d in future:
            # Only a departure still at the time this move set; a later edit stays.
            restored_ids += [str(r["id"]) for r in write(
                """update spreeblick.dates set start_at = %(s)s::timestamptz
                    where id = %(d)s::uuid
                      and (%(m)s::timestamptz is null or start_at = %(m)s::timestamptz)
                    returning id""", {"s": before["start_at"], "d": d, "m": moved_to})]
        restored = len(restored_ids)
        return {"dates_restored": restored, "dates_left_as_is": 1 - len(future),
                "dates_changed_since": len(future) - restored, "restored_date_ids": restored_ids}
