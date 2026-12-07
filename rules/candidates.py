"""Build the candidate set for a planned month."""
from __future__ import annotations

import hashlib

from core import db
from guardrails import hard_limits
from metrics import sales
from rules import comparable_slots, performance, precedence, reallocation, rollup, season

SLOT_QUERY = """
    select distinct weekday, slot_time from spreeblick.history
     where experience_id = %(e)s::uuid
       and extract(year  from local_date) = %(y)s
       and extract(month from local_date) = %(m)s
"""


def _candidate_id(*parts: str) -> str:
    return hashlib.sha256("|".join(parts).encode()).hexdigest()[:12]


def _experiences() -> list[dict]:
    return db.query(
        """select id, title, caution, max_participants from spreeblick.experiences
            where vendor_id = %(vendor)s::uuid and status = 'active' order by title""",
        db.VENDOR,
    )


def _overrides() -> dict[str, dict]:
    return {r["experience_id"]: r["rule_overrides"] for r in db.query(
        "select experience_id, rule_overrides from spreeblick.experience_settings")}


def _channel_setup() -> tuple[dict[str, list[dict]], list[dict]]:
    """Each experience's standing allocations, and the account's channels."""
    standing: dict[str, list[dict]] = {}
    for r in db.query(
        """select ca.experience_id, ca.channel_id, c.name, ca.quota_seats
             from spreeblick.channel_allocations ca
             join spreeblick.channels c on c.id = ca.channel_id
            where ca.date_id is null"""):
        standing.setdefault(str(r["experience_id"]), []).append(r)
    channels = db.query(
        """select id, name, commission_pct, integration_depth, active
             from spreeblick.channels where vendor_id = %(vendor)s::uuid""", db.VENDOR)
    return standing, channels


def build(target_year: int, target_month: int) -> dict:
    """Candidates, gates and season data for one planned month."""
    db.assert_in_range(target_year, target_month)
    base_year, month = db.baseline_for(target_year, target_month)

    exps = _experiences()
    caution_by = {e["id"]: e["caution"] for e in exps}
    overrides = _overrides()

    gates, comparable, slot_counts, planned_slots = {}, set(), {}, {}
    for e in exps:
        planned_slots[e["id"]] = db.query(SLOT_QUERY, {"e": e["id"], "y": target_year, "m": month})
        g = comparable_slots.changed_since_baseline(
            db.query(SLOT_QUERY, {"e": e["id"], "y": base_year, "m": month}),
            planned_slots[e["id"]],
        )
        gates[e["id"]] = g
        comparable |= set(g["matched"])
        slot_counts[e["id"]] = len(g["matched"])

    exp_metrics = sales.experience_metrics(base_year, month)
    channels_by = {m["experience_id"]: m["channel_count"] for m in exp_metrics}
    active = {str(e["id"]) for e in exps}
    slots = [s for s in sales.slot_metrics(base_year, month) if str(s["experience_id"]) in active]

    # Layer 2 -> Layer 3 -> rollup
    fired = performance.evaluate(slots, comparable, caution_by, channels_by, overrides)
    kept, _ = precedence.select(fired)
    rolled = rollup.promote(kept, slot_counts)

    # Layer 1: season baseline per experience
    covered = {(k["experience_id"], k["weekday"], k["slot_time"]) for k in kept}
    season_cands = []
    for e in exps:
        baseline = season.baseline_for(e["id"], month)
        current = season.current_kind(e["id"], target_year, month)
        if not baseline or not current or baseline["target_kind"] == current:
            continue
        uncovered = [s for s in planned_slots[e["id"]]
                     if (e["id"], s["weekday"], s["slot_time"]) not in covered]
        if not uncovered:
            continue
        season_cands.append({
            "rule_code": "season_baseline", "level": "experience",
            "experience_id": e["id"], "experience": e["title"],
            "weekday": "*", "slot_time": "*", "caution": e["caution"],
            "action_type": "assign_price_list",
            "payload": {"target_kind": baseline["target_kind"]},
            "evidence": {"band": baseline["band"], "from_kind": current,
                         "slots_covered": len(uncovered)},
            "slots": uncovered,
        })

    standing, channels = _channel_setup()
    capacity = {str(e["id"]): e["max_participants"] for e in exps}

    # Guardrails: drop rejected candidates.
    candidates, rejections = [], []
    for c in season_cands + rolled:
        if c["rule_code"] == "unexposed":
            eid = str(c["experience_id"])
            payload = reallocation.unexposed(c["payload"], standing.get(eid, []), channels,
                                             capacity[eid])
            if payload is None:
                rejections.append({
                    "rule_code": c["rule_code"], "experience": c["experience"],
                    "rejected_by": "no_channel_to_add",
                    "explanation": "no active, fully integrated channel is free to take "
                                   "seats from the one channel this experience sells through",
                })
                continue
            c = {**c, "payload": payload}
        verdict = hard_limits.apply_guardrails(c, month)
        if verdict["ok"]:
            action = verdict["action"]
            action["candidate_id"] = _candidate_id(
                action["rule_code"], action["experience_id"],
                action.get("weekday", "*"), action.get("slot_time", "*"))
            candidates.append(action)
        else:
            rejections.append({
                "rule_code": c["rule_code"], "experience": c["experience"],
                "rejected_by": verdict["rejected_by"],
                "explanation": verdict["explanation"],
            })

    return {
        "target": {"year": target_year, "month": target_month},
        "baseline": {"year": base_year, "month": month},
        "experiences": exps,
        "gates": gates,
        "slots": slots,
        "experience_metrics": exp_metrics,
        "candidates": candidates,
        "guardrail_rejections": rejections,
    }
