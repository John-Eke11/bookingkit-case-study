"""Promote slot findings to the broadest level at which they are true."""
from collections import defaultdict

# Majority, not unanimity: underpriced fires on 6 of 7 Sundowner slots, not 7.
MAJORITY = 0.5


def promote(findings: list[dict], slot_counts: dict[str, int]) -> list[dict]:
    """Collapse a rule firing on a majority of an experience's slots into one finding."""
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for f in findings:
        grouped[(f["experience_id"], f["rule_code"])].append(f)

    out = []
    for (eid, code), group in grouped.items():
        total = slot_counts.get(eid, len(group))
        if total and len(group) / total > MAJORITY:
            out.append({
                "rule_code": code, "experience_id": eid,
                "experience": group[0]["experience"],
                "level": "experience",
                "slots_firing": len(group), "slots_total": total,
                "evidence": [
                    {"weekday": g["weekday"], "slot_time": g["slot_time"], **g["evidence"]}
                    for g in group
                ],
                "action_type": group[0]["action_type"],
                "payload": group[0]["payload"],
                "caution": group[0]["caution"],
            })
        else:
            out.extend({**g, "level": "slot"} for g in group)
    return out
