"""Layer 3: one action per slot."""

# Rule order, first wins.
ORDER = ("unexposed", "dependent", "underpriced", "quiet")
RANK = {code: i for i, code in enumerate(ORDER)}


def select(candidates: list[dict]) -> tuple[list[dict], list[dict]]:
    """Return (kept, superseded), one action per slot."""
    by_slot: dict[tuple, list[dict]] = {}
    for c in candidates:
        by_slot.setdefault(
            (c["experience_id"], c["weekday"], c["slot_time"]), []
        ).append(c)

    kept, superseded = [], []
    for group in by_slot.values():
        group.sort(key=lambda c: RANK.get(c["rule_code"], len(ORDER)))
        kept.append(group[0])
        for loser in group[1:]:
            superseded.append({**loser, "superseded_by": group[0]["rule_code"]})
    return kept, superseded
