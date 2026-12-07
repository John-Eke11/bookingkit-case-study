"""Each planned appointment's change log, with the bookings made after each change."""
from datetime import datetime

from core import db

LOGGED = ["assign_price_list", "set_quota", "move_time", "revert",
          "edit_prices", "edit_channel_seats", "edit_experience"]


def _entries(r: dict, by_id: dict, dates: dict, kinds: dict, names: dict,
             was: dict, experience_id: str) -> list[tuple[str, dict]]:
    """(date_id, entry) for each of the given appointments this audit row changed."""
    before, after = r["payload_before"] or {}, r["payload_after"] or {}
    action = r["action"]
    out = []

    if action == "revert":
        orig = by_id.get(str(after.get("reverted_audit_log_id")))
        if orig is None:
            return []
        restored = after.get("restored") or {}
        o_before, o_after = orig["payload_before"] or {}, orig["payload_after"] or {}
        if orig["action"] == "assign_price_list":
            for d in restored.get("restored_date_ids") or []:
                out.append((d, {"what": "price_list",
                                "from": kinds.get((o_after.get("price_list_id") or {}).get(d)),
                                "to": kinds.get((o_before.get("price_list_id") or {}).get(d))}))
        elif orig["action"] == "move_time":
            for d in restored.get("restored_date_ids") or []:
                out.append((d, {"what": "start_time", "from": o_after.get("start_at"),
                                "to": o_before.get("start_at")}))
        elif orig["action"] == "set_quota":
            for d, seats in (restored.get("seats_restored") or {}).items():
                out.append((d, {"what": "channel_seats",
                                "seats": [{"channel": names.get(s["channel_id"]),
                                           "from": s["from"], "to": s["to"]} for s in seats]}))
        return [(d, {**e, "scope": "appointment"}) for d, e in out if d in dates]

    if action == "assign_price_list":
        for d, to in (after.get("price_list_id") or {}).items():
            out.append((d, {"what": "price_list",
                            "from": kinds.get((before.get("price_list_id") or {}).get(d)),
                            "to": kinds.get(to)}))
    elif action == "set_quota":
        had = before.get("seats") or was
        seats = [{"channel": names.get(str(a["channel_id"])),
                  "from": had.get(str(a["channel_id"]), 0), "to": a["quota_seats"]}
                 for a in after.get("allocations") or []]
        out += [(d, {"what": "channel_seats", "seats": seats}) for d in after.get("date_ids") or []]
    elif action == "move_time":
        out.append((after.get("date_id"), {"what": "start_time", "from": before.get("start_at"),
                                           "to": after.get("start_at")}))
    out = [(d, {**e, "scope": "appointment"}) for d, e in out if d in dates]

    # Edits to the whole experience, on the appointments they reach.
    if str(after.get("experience_id")) != str(experience_id):
        return out
    changes = after.get("changes") or []
    for d, row in dates.items():
        if action == "edit_prices":
            mine = [c for c in changes if c["kind"] == row["price_list"]]
            if mine:
                out.append((d, {"scope": "experience", "what": "prices", "changes": mine}))
        elif action == "edit_channel_seats" and changes:
            out.append((d, {"scope": "experience", "what": "channel_seats",
                            "seats": [{"channel": c["channel"], "from": c["from"], "to": c["to"]}
                                      for c in changes]}))
        elif action == "edit_experience":
            cap = [c for c in changes if c["field"] == "max_participants"]
            if cap:
                out.append((d, {"scope": "experience", "what": "capacity",
                                "from": cap[0]["from"], "to": cap[0]["to"]}))
    return out


def _bookings(entries: list[dict], bookings: list[dict]) -> None:
    """Give each confirmed booking to the latest change made before it."""
    for e in entries:
        e["bookings"] = {"count": 0, "seats": 0, "by_channel": {}}
    for b in bookings:
        made = datetime.fromisoformat(b["created_at"])
        latest = None
        for e in entries:
            if datetime.fromisoformat(e["applied_at"]) <= made:
                latest = e
        if latest is None:
            continue
        tally = latest["bookings"]
        tally["count"] += 1
        tally["seats"] += b["quantity"]
        ch = tally["by_channel"].setdefault(b["channel"], {"channel": b["channel"],
                                                          "bookings": 0, "seats": 0})
        ch["bookings"] += 1
        ch["seats"] += b["quantity"]
    for e in entries:
        e["bookings"]["by_channel"] = sorted(e["bookings"]["by_channel"].values(),
                                             key=lambda c: -c["seats"])


def for_dates(experience_id: str, rows: list[dict], standing: list[dict]) -> dict[str, list]:
    """{date_id: change log, newest first}. Rows carry date_id and their price list."""
    dates = {str(r["date_id"]): r for r in rows}
    if not dates:
        return {}
    kinds = {str(r["id"]): r["kind"] for r in db.query(
        "select id, kind from spreeblick.price_lists where experience_id = %(e)s::uuid",
        {"e": experience_id})}
    names = {str(r["id"]): r["name"] for r in db.query("select id, name from spreeblick.channels")}
    was = {str(c["channel_id"]): c["quota_seats"] for c in standing}
    audit = db.query(
        """select al.id, al.action, al.plan_item_id, al.payload_before, al.payload_after,
                  al.applied_at, p.id as plan_id, p.target_month
             from spreeblick.audit_log al
             left join spreeblick.plan_items pi on pi.id = al.plan_item_id
             left join spreeblick.plans p on p.id = pi.plan_id
            where al.action = any(%(a)s)
            order by al.applied_at""", {"a": LOGGED})
    by_id = {str(r["id"]): r for r in audit}

    log: dict[str, list] = {d: [] for d in dates}
    for r in audit:
        # A plan's change is "recommendations"; her edits and her undos are hers.
        planned = r["plan_item_id"] is not None and r["action"] != "revert"
        for d, entry in _entries(r, by_id, dates, kinds, names, was, experience_id):
            log[d].append({"audit_log_id": r["id"], "applied_at": r["applied_at"],
                           "source": "recommendations" if planned else "you",
                           "plan_id": r["plan_id"] if planned else None,
                           "plan_month": r["target_month"] if planned else None, **entry})

    bookings: dict[str, list] = {}
    for b in db.query(
        """select b.date_id, b.created_at, b.quantity, c.name as channel
             from spreeblick.bookings b join spreeblick.channels c on c.id = b.channel_id
            where b.date_id = any(%(d)s::uuid[]) and b.status = 'confirmed'
            order by b.created_at""", {"d": list(dates)}):
        bookings.setdefault(str(b["date_id"]), []).append(b)

    for d, entries in log.items():
        _bookings(entries, bookings.get(d, []))
        entries.reverse()
    return log
