"""Layer 0: which slots can be compared between the baseline and planned months."""
from typing import Iterable

def _keys(rows: Iterable[dict]) -> set[tuple[str, str]]:
    return {(r["weekday"], r["slot_time"]) for r in rows}


def changed_since_baseline(baseline: list[dict], planned: list[dict]) -> dict:
    """Slots added in the planned month and dropped from the baseline."""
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
    }

