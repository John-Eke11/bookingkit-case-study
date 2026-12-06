"""Layer 0: which slots can be compared between the baseline and planned months.

A set comparison on (weekday, start time), not a field-by-field diff. Capacity and channel
changes are not gate conditions; fill rate already normalises for capacity.
"""
from typing import Iterable

# A slot moved by thirty minutes reads as one dropped and one added. Linking them is a
# later feature, not a tolerance window here.
MATCH_ON = ("weekday", "slot_time")


def _keys(rows: Iterable[dict]) -> set[tuple[str, str]]:
    return {(r["weekday"], r["slot_time"]) for r in rows}


def changed_since_baseline(baseline: list[dict], planned: list[dict]) -> dict:
    """Compare two months' slot sets.

    added   -- in planned only. Excluded from the performance rules; takes the season
               baseline instead, so it is never left unpriced.
    dropped -- in baseline only. Analysed, because it explains last year's numbers, but
               produces no action.
    """
    b, p = _keys(baseline), _keys(planned)
    added = sorted(p - b)
    dropped = sorted(b - p)

    status = {k: "matched" for k in (b & p)}
    status |= {k: "new_slot" for k in added}
    status |= {k: "dropped_slot" for k in dropped}

    return {
        "matched": sorted(b & p),
        "added": [{"weekday": w, "slot_time": t} for w, t in added],
        "dropped": [{"weekday": w, "slot_time": t} for w, t in dropped],
        "status_by_slot": status,
        "differs": bool(added or dropped),
    }


def comparable_slots(baseline: list[dict], planned: list[dict]) -> set[tuple[str, str]]:
    """Slots the performance rules may run on."""
    return _keys(baseline) & _keys(planned)
