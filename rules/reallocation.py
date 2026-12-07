"""Seat moves for unexposed: from the one channel an experience sells through to a new one."""
from __future__ import annotations

import math

SELECTOR = "lowest_commission_unallocated"


def unexposed(payload: dict, allocations: list[dict], channels: list[dict],
              capacity: int) -> dict | None:
    """The payload with the move resolved, or None when there is no channel to move to.

    Seats come off the sole allocated channel and go to the lowest-commission channel that
    is active, not yet allocated and not of the excluded integration depth."""
    if payload.get("add_channel") != SELECTOR or len(allocations) != 1:
        return None
    source = allocations[0]
    exclude = payload.get("exclude_integration_depth")
    options = sorted(
        (c for c in channels
         if c["active"] and str(c["id"]) != str(source["channel_id"])
         and c["integration_depth"] != exclude),
        key=lambda c: (float(c["commission_pct"]), c["name"]))
    if not options:
        return None
    target = options[0]

    seats = math.ceil(round(capacity * float(payload["seats_pct_of_capacity"]) / 100, 6))
    if not 0 < seats < source["quota_seats"]:
        return None
    return {
        **payload,
        "add_channel": target["name"],
        "from_channel": source["name"],
        "seats": seats,
        "allocations": [
            {"channel_id": str(source["channel_id"]), "channel": source["name"],
             "quota_seats": source["quota_seats"] - seats},
            {"channel_id": str(target["id"]), "channel": target["name"], "quota_seats": seats},
        ],
    }
