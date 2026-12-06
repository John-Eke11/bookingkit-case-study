"""The write actions (§6.2) as commands. Deterministic, run only after approval, never by a model.

Each action is one class holding both halves of a change:

    from_item  resolve a plan item's payload into concrete rows, or raise StalePlan
    apply      re-run the guardrails, check ownership, write, and record an audit_log row
               in the same transaction
    undo       reverse that change for future dates, using only what apply recorded

`undo` reads the audit_log row, not the plan item or the table's current contents, so it
reverses exactly the rows its own apply wrote and leaves every other change alone.
"""
from __future__ import annotations

import calendar
import datetime as dt
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar

import db
from engine import guardrails
from errors import GuardrailRejection, StalePlan

REASON_CODES = {"price_too_low", "price_too_high", "wrong_slot", "channel_not_wanted",
                "already_handled", "disagree_with_reading", "other"}

# §6.1 takes the verb; plan_items.decision stores the past tense.
DECISION_STORED = {"approve": "approved", "edit": "edited", "reject": "rejected"}


def _month_of(date_ids: list[str]) -> list[dict]:
    return db.query(
        """select id, experience_id, start_at, price_list_id, status
             from spreeblick.dates where id = any(%(d)s::uuid[])""",
        {"d": list(date_ids)},
    )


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
    verdict = guardrails.apply_guardrails(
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


@dataclass(frozen=True)
class AssignPriceList(Action):
    """Point dates at a price list. Repricing a date with bookings is allowed."""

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
        future = set(_future_ids(write, list(mapping)))
        for date_id in future:
            write("""update spreeblick.dates set price_list_id = %(p)s::uuid
                      where id = %(d)s::uuid""", {"p": mapping[date_id], "d": date_id})
        return {"dates_restored": len(future), "dates_left_as_is": len(mapping) - len(future)}


@dataclass(frozen=True)
class SetQuota(Action):
    """Insert date-scoped allocations. Existing rows, standing or dated, are never edited."""

    name: ClassVar[str] = "set_quota"
    item: dict
    date_ids: list[str]
    allocations: list[dict]
    valid_from: str
    valid_to: str
    release_days_before: int | None
    reason: str

    @classmethod
    def from_item(cls, item: dict, reason: str) -> SetQuota:
        payload = item["payload"] or {}
        return cls(item, payload.get("date_ids") or [], _allocations(item, payload),
                   payload.get("valid_from") or _month_bounds(item["target_month"])[0],
                   payload.get("valid_to") or _month_bounds(item["target_month"])[1],
                   payload.get("release_days_before"), reason)

    def apply(self) -> dict:
        item = self.item
        _guard(item, item["payload"])

        with db.transaction() as write:
            rows = write(
                "select id, experience_id from spreeblick.dates where id = any(%(d)s::uuid[])",
                {"d": list(self.date_ids)})
            _assert_owned(rows, self.date_ids, item["experience_id"])

            inserted = []
            for date_id in self.date_ids:
                for a in self.allocations:
                    new = write(
                        """insert into spreeblick.channel_allocations
                             (experience_id, channel_id, date_id, quota_seats,
                              valid_from, valid_to, release_days_before)
                           values (%(e)s::uuid, %(c)s::uuid, %(d)s::uuid, %(q)s,
                                   %(f)s::date, %(t)s::date, %(r)s)
                           returning id""",
                        {"e": item["experience_id"], "c": a["channel_id"], "d": date_id,
                         "q": a["quota_seats"], "f": self.valid_from, "t": self.valid_to,
                         "r": self.release_days_before})
                    inserted.append({"id": str(new[0]["id"]), "date_id": str(date_id)})

            log_id = _log(write, plan_item_id=item["id"], action=self.name,
                          before=None,
                          after={"inserted": inserted, "allocations": self.allocations,
                                 "date_ids": list(self.date_ids),
                                 "valid_from": self.valid_from, "valid_to": self.valid_to,
                                 "release_days_before": self.release_days_before,
                                 "reason": self.reason})
        return {"audit_log_id": log_id, "allocations_written": len(inserted)}

    @staticmethod
    def undo(write, row: dict) -> dict:
        inserted = (row["payload_after"] or {}).get("inserted")
        if inserted is None:
            raise GuardrailRejection(
                "not_revertible",
                "this quota change predates per-row logging, so the rows it added "
                "cannot be told apart from others; revert it by hand")
        dates = sorted({r["date_id"] for r in inserted})
        future = set(_future_ids(write, dates))
        ids = [r["id"] for r in inserted if r["date_id"] in future]
        removed = write(
            """delete from spreeblick.channel_allocations
                where id = any(%(i)s::uuid[]) returning id""", {"i": ids}) if ids else []
        return {"allocations_removed": len(removed),
                "dates_left_as_is": len(dates) - len(future)}


@dataclass(frozen=True)
class MoveTime(Action):
    """Move one departure. Refused if the date already has bookings (guardrail 7)."""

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
        future = _future_ids(write, [date_id])
        for d in future:
            write("""update spreeblick.dates set start_at = %(s)s::timestamptz
                      where id = %(d)s::uuid""", {"s": before["start_at"], "d": d})
        return {"dates_restored": len(future), "dates_left_as_is": 1 - len(future)}


ACTIONS: dict[str, type[Action]] = {a.name: a for a in (AssignPriceList, SetQuota, MoveTime)}


def command_for(item: dict, reason: str) -> Action:
    action = ACTIONS.get(item["action_type"])
    if action is None:
        raise StalePlan(f"unsupported action_type {item['action_type']!r}")
    return action.from_item(item, reason)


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


def _month_bounds(target_month: Any) -> tuple[str, str]:
    """First and last day of the target month, as ISO dates."""
    year, month = int(str(target_month)[:4]), int(str(target_month)[5:7])
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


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


def _allocations(item: dict, payload: dict) -> list[dict]:
    """A quota payload names allocations, a channel to add, or a cap; all resolve to rows."""
    if payload.get("allocations"):
        return payload["allocations"]
    if payload.get("add_channel"):
        row = db.query_one("select id from spreeblick.channels where name = %(n)s",
                           {"n": payload["add_channel"]})
        if row is None:
            raise StalePlan(f"no channel named {payload['add_channel']!r}")
        return [{"channel_id": str(row["id"]),
                 "quota_seats": payload.get("seats") or 0}]

    cap = payload.get("cap_pct")
    if cap is None:
        raise StalePlan("quota payload names neither allocations, a channel nor a cap")
    rows = db.query(
        """select ca.channel_id, ca.quota_seats from spreeblick.channel_allocations ca
             join spreeblick.channels c on c.id = ca.channel_id
            where ca.experience_id = %(e)s::uuid and ca.date_id is null
              and c.commission_pct > 0""",
        {"e": item["experience_id"]})
    if not rows:
        raise StalePlan("no commissioned allocation to cap")
    return [{"channel_id": str(r["channel_id"]),
             "quota_seats": int((r["quota_seats"] or 0) * float(cap))} for r in rows]
