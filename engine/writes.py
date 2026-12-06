"""The four write tools (§6.2). Deterministic, invoked only after approval, never by a model.

Each one re-runs the guardrails against the values actually being written, validates
ownership, reads the current state inside the transaction, and writes its audit_log row in
that same transaction.
"""
from __future__ import annotations

from typing import Any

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


def assign_price_list(item: dict, date_ids: list[str], price_list_id: str,
                      reason: str) -> dict:
    """Point the given dates at a price list. Repricing a date with bookings is allowed."""
    _guard(item, {**item["payload"], "target_kind": item["payload"].get("target_kind")})

    owner = db.query_one(
        "select experience_id from spreeblick.price_lists where id = %(p)s::uuid",
        {"p": price_list_id})
    if owner is None:
        raise StalePlan(f"no price list {price_list_id}")
    if str(owner["experience_id"]) != str(item["experience_id"]):
        raise GuardrailRejection("ownership",
                                 "that price list belongs to another experience")

    with db.transaction() as write:
        rows = write(
            """select id, experience_id, price_list_id from spreeblick.dates
                where id = any(%(d)s::uuid[]) for update""",
            {"d": list(date_ids)})
        _assert_owned(rows, date_ids, item["experience_id"])

        before = {str(r["id"]): str(r["price_list_id"]) for r in rows}
        write(
            """update spreeblick.dates set price_list_id = %(p)s::uuid
                where id = any(%(d)s::uuid[])""",
            {"p": price_list_id, "d": list(date_ids)})
        after = {k: str(price_list_id) for k in before}

        log_id = _log(write, plan_item_id=item["id"], action="assign_price_list",
                      before={"price_list_id": before},
                      after={"price_list_id": after, "reason": reason})
    return {"audit_log_id": log_id, "dates_changed": len(before)}


def set_quota(item: dict, date_ids: list[str], allocations: list[dict],
              valid_from: str, valid_to: str, release_days_before: int | None,
              reason: str) -> dict:
    """Insert date-scoped allocations. The standing experience-level row is never edited."""
    _guard(item, item["payload"])

    with db.transaction() as write:
        rows = write(
            "select id, experience_id from spreeblick.dates where id = any(%(d)s::uuid[])",
            {"d": list(date_ids)})
        _assert_owned(rows, date_ids, item["experience_id"])

        before = write(
            """select date_id, channel_id, quota_seats, release_days_before
                 from spreeblick.channel_allocations
                where experience_id = %(e)s::uuid and date_id = any(%(d)s::uuid[])""",
            {"e": item["experience_id"], "d": list(date_ids)})

        written = 0
        for date_id in date_ids:
            for a in allocations:
                write(
                    """insert into spreeblick.channel_allocations
                         (experience_id, channel_id, date_id, quota_seats,
                          valid_from, valid_to, release_days_before)
                       values (%(e)s::uuid, %(c)s::uuid, %(d)s::uuid, %(q)s,
                               %(f)s::date, %(t)s::date, %(r)s)""",
                    {"e": item["experience_id"], "c": a["channel_id"], "d": date_id,
                     "q": a["quota_seats"], "f": valid_from, "t": valid_to,
                     "r": release_days_before})
                written += 1

        log_id = _log(write, plan_item_id=item["id"], action="set_quota",
                      before={"allocations": before},
                      after={"allocations": allocations, "date_ids": list(date_ids),
                             "valid_from": valid_from, "valid_to": valid_to,
                             "release_days_before": release_days_before,
                             "reason": reason})
    return {"audit_log_id": log_id, "allocations_written": written}


def move_time(item: dict, date_id: str, new_start_at: str, reason: str) -> dict:
    """Move one departure. Refused if the date already has bookings (guardrail 7)."""
    booked = db.query_one(
        """select count(*) as n from spreeblick.bookings
            where date_id = %(d)s::uuid and status = 'confirmed'""",
        {"d": date_id})
    _guard(item, item["payload"], has_bookings=bool(booked and booked["n"]))

    with db.transaction() as write:
        rows = write(
            """select id, experience_id, start_at from spreeblick.dates
                where id = %(d)s::uuid for update""", {"d": date_id})
        _assert_owned(rows, [date_id], item["experience_id"])

        before = {"start_at": str(rows[0]["start_at"])}
        write("update spreeblick.dates set start_at = %(s)s::timestamptz where id = %(d)s::uuid",
              {"s": new_start_at, "d": date_id})

        log_id = _log(write, plan_item_id=item["id"], action="move_time",
                      before=before,
                      after={"start_at": new_start_at, "reason": reason})
    return {"audit_log_id": log_id}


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


def _future_ids(write, date_ids: list[str]) -> list[str]:
    """Bookings already taken at a changed price stand; only future dates are restored."""
    if not date_ids:
        return []
    rows = write(
        """select id from spreeblick.dates
            where id = any(%(d)s::uuid[]) and start_at > now()""",
        {"d": list(date_ids)})
    return [str(r["id"]) for r in rows]


def _restore(write, row: dict) -> dict:
    before, action = row["payload_before"] or {}, row["action"]

    if action == "assign_price_list":
        mapping = before.get("price_list_id") or {}
        future = set(_future_ids(write, list(mapping)))
        changed = 0
        for date_id, price_list_id in mapping.items():
            if date_id not in future:
                continue
            write("""update spreeblick.dates set price_list_id = %(p)s::uuid
                      where id = %(d)s::uuid""", {"p": price_list_id, "d": date_id})
            changed += 1
        return {"dates_restored": changed,
                "dates_left_as_is": len(mapping) - changed}

    if action == "set_quota":
        after = row["payload_after"] or {}
        future = _future_ids(write, after.get("date_ids") or [])
        removed = write(
            """delete from spreeblick.channel_allocations
                where date_id = any(%(d)s::uuid[]) returning id""",
            {"d": future})
        for a in before.get("allocations") or []:
            if str(a.get("date_id")) in set(future):
                write(
                    """insert into spreeblick.channel_allocations
                         (experience_id, channel_id, date_id, quota_seats,
                          release_days_before)
                       select %(e)s::uuid, %(c)s::uuid, %(d)s::uuid, %(q)s, %(r)s""",
                    {"e": a.get("experience_id"), "c": a["channel_id"],
                     "d": a["date_id"], "q": a["quota_seats"],
                     "r": a.get("release_days_before")})
        return {"allocations_removed": len(removed),
                "dates_left_as_is": len(after.get("date_ids") or []) - len(future)}

    if action == "move_time":
        item = db.query_one(
            """select pi.proposed_payload from spreeblick.plan_items pi
                where pi.id = %(i)s::uuid""", {"i": row["plan_item_id"]})
        date_ids = ((item or {}).get("proposed_payload") or {}).get("date_ids") or []
        future = _future_ids(write, date_ids)
        for date_id in future:
            write("""update spreeblick.dates set start_at = %(s)s::timestamptz
                      where id = %(d)s::uuid""",
                  {"s": before.get("start_at"), "d": date_id})
        return {"dates_restored": len(future),
                "dates_left_as_is": len(date_ids) - len(future)}

    raise GuardrailRejection("not_revertible", f"cannot revert action {action!r}")
