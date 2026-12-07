"""set_quota: add date-scoped channel allocations."""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from typing import Any, ClassVar

from actions.base import Action, _assert_owned, _future_ids, _guard, _log
from core import db
from core.errors import GuardrailRejection, StalePlan


@dataclass(frozen=True)
class SetQuota(Action):
    """Insert date-scoped channel allocations."""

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
        _assert_destination_active(item["payload"])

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
        # Only rows still holding the seats this change wrote; a later edit stays.
        wrote = {str(a["channel_id"]): a["quota_seats"]
                 for a in (row["payload_after"] or {}).get("allocations") or []}
        rows = write("""select id, channel_id, quota_seats from spreeblick.channel_allocations
                         where id = any(%(i)s::uuid[])""", {"i": ids}) if ids else []
        unchanged = [str(r["id"]) for r in rows
                     if not wrote or wrote.get(str(r["channel_id"])) == r["quota_seats"]]
        removed = write(
            """delete from spreeblick.channel_allocations
                where id = any(%(i)s::uuid[]) returning id, date_id, channel_id, quota_seats""",
            {"i": unchanged}) if unchanged else []
        return {"allocations_removed": len(removed),
                "dates_left_as_is": len(dates) - len(future),
                "allocations_changed_since": len(rows) - len(unchanged),
                "seats_restored": _seats_now(write, row, removed)}


def _seats_now(write, row: dict, removed: list[dict]) -> dict[str, list[dict]]:
    """Per appointment, each channel's seats before and after the undo."""
    out: dict[str, list[dict]] = {}
    for r in removed:
        now = write(
            """select quota_seats from spreeblick.channel_allocations
                where channel_id = %(c)s::uuid
                  and (date_id = %(d)s::uuid
                       or (date_id is null and experience_id =
                           (select experience_id from spreeblick.dates where id = %(d)s::uuid)))
                order by date_id nulls last, created_at desc limit 1""",
            {"c": r["channel_id"], "d": r["date_id"]})
        out.setdefault(str(r["date_id"]), []).append(
            {"channel_id": str(r["channel_id"]), "from": r["quota_seats"],
             "to": now[0]["quota_seats"] if now else 0})
    return out


def _assert_destination_active(payload: dict) -> None:
    """A seat move to a channel switched off since the plan was made is out of date."""
    if not (payload.get("allocations") and payload.get("add_channel")):
        return
    row = db.query_one("select active from spreeblick.channels where name = %(n)s",
                       {"n": payload["add_channel"]})
    if row is None or not row["active"]:
        raise StalePlan(f"{payload['add_channel']} has been switched off since this plan "
                        f"was made")


def _month_bounds(target_month: Any) -> tuple[str, str]:
    """First and last day of the target month, as ISO dates."""
    year, month = int(str(target_month)[:4]), int(str(target_month)[5:7])
    last = calendar.monthrange(year, month)[1]
    return f"{year:04d}-{month:02d}-01", f"{year:04d}-{month:02d}-{last:02d}"


def _allocations(item: dict, payload: dict) -> list[dict]:
    """Resolve a quota payload (allocations, a channel, or a cap) into allocation rows."""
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
