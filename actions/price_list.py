"""assign_price_list: point dates at another price list."""
from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar

from actions.base import Action, _assert_owned, _future_ids, _guard, _log
from core import db
from core.errors import GuardrailRejection, StalePlan


@dataclass(frozen=True)
class AssignPriceList(Action):
    """Point dates at a price list."""

    name: ClassVar[str] = "assign_price_list"
    item: dict
    date_ids: list[str]
    price_list_id: str
    reason: str

    @classmethod
    def from_item(cls, item: dict, reason: str) -> AssignPriceList:
        payload = item["payload"] or {}
        row = db.query_one(
            """select id from spreeblick.price_lists
                where experience_id = %(e)s::uuid and kind = %(k)s""",
            {"e": item["experience_id"], "k": payload.get("target_kind")})
        if row is None:
            raise StalePlan(f"no {payload.get('target_kind')} price list")
        return cls(item, payload.get("date_ids") or [], str(row["id"]), reason)

    def apply(self) -> dict:
        item = self.item
        _guard(item, {**item["payload"], "target_kind": item["payload"].get("target_kind")})

        owner = db.query_one(
            "select experience_id from spreeblick.price_lists where id = %(p)s::uuid",
            {"p": self.price_list_id})
        if owner is None:
            raise StalePlan(f"no price list {self.price_list_id}")
        if str(owner["experience_id"]) != str(item["experience_id"]):
            raise GuardrailRejection("ownership",
                                     "that price list belongs to another experience")

        with db.transaction() as write:
            rows = write(
                """select id, experience_id, price_list_id from spreeblick.dates
                    where id = any(%(d)s::uuid[]) for update""",
                {"d": list(self.date_ids)})
            _assert_owned(rows, self.date_ids, item["experience_id"])

            before = {str(r["id"]): str(r["price_list_id"]) for r in rows}
            write(
                """update spreeblick.dates set price_list_id = %(p)s::uuid
                    where id = any(%(d)s::uuid[])""",
                {"p": self.price_list_id, "d": list(self.date_ids)})
            after = {k: str(self.price_list_id) for k in before}

            log_id = _log(write, plan_item_id=item["id"], action=self.name,
                          before={"price_list_id": before},
                          after={"price_list_id": after, "reason": self.reason})
        return {"audit_log_id": log_id, "dates_changed": len(before)}

    @staticmethod
    def undo(write, row: dict) -> dict:
        mapping = (row["payload_before"] or {}).get("price_list_id") or {}
        set_to = (row["payload_after"] or {}).get("price_list_id") or {}
        future = set(_future_ids(write, list(mapping)))
        restored_ids = []
        for date_id in future:
            # Only a date still on the list this change set; a later edit stays.
            restored_ids += [str(r["id"]) for r in write(
                """update spreeblick.dates set price_list_id = %(p)s::uuid
                    where id = %(d)s::uuid
                      and (%(a)s::uuid is null or price_list_id = %(a)s::uuid)
                    returning id""",
                {"p": mapping[date_id], "d": date_id, "a": set_to.get(date_id)})]
        restored = len(restored_ids)
        return {"dates_restored": restored, "dates_left_as_is": len(mapping) - len(future),
                "dates_changed_since": len(future) - restored, "restored_date_ids": restored_ids}
