"""Layer 2: the four performance rules."""
from core import db
from rules import caution as caution_mod


def thresholds(code: str) -> dict:
    row = db.query_one(
        "select thresholds from spreeblick.rules where code = %(c)s", {"c": code}
    )
    if not row:
        raise ValueError(f"no rules row for {code!r}")
    return dict(row["thresholds"])


def _all_thresholds() -> dict[str, dict]:
    return {r["code"]: dict(r["thresholds"])
            for r in db.query("select code, thresholds from spreeblick.rules")}


def _effective(stored: dict[str, dict], code: str, caution: str,
               overrides: dict | None) -> dict:
    if code not in stored:
        raise ValueError(f"no rules row for {code!r}")
    # Apply operator overrides, then caution.
    t = stored[code] | (overrides or {}).get(code, {}).get("thresholds", {})
    return caution_mod.apply(t, caution)


RULES = ("quiet", "dependent", "underpriced", "unexposed")


def in_use(caution: str, overrides: dict | None = None,
           stored: dict[str, dict] | None = None) -> dict[str, dict]:
    """Each rule's thresholds as a run applies them: stored, then overrides, then caution."""
    stored = stored if stored is not None else _all_thresholds()
    return {code: _effective(stored, code, caution, overrides) for code in RULES}


def _quiet(slot: dict, t: dict) -> dict | None:
    peer = slot.get("peer_mean_fill_rate_within_experience")
    if peer in (None, 0):
        return None
    ratio = float(slot["fill_rate"]) / float(peer)
    if ratio >= t["max_ratio_to_peer_avg"] or slot["n_bookings"] < t["min_bookings"]:
        return None
    return {
        "action_type": "assign_price_list",
        "payload": {"target_kind": t.get("target_kind", "off_peak")},
        "evidence": {"fill_rate": slot["fill_rate"], "peer_mean": float(peer),
                     "ratio": round(ratio, 4), "n_bookings": slot["n_bookings"]},
    }


def _dependent(slot: dict, t: dict) -> dict | None:
    share = slot.get("commissioned_share")
    if share is None:
        return None
    if (float(share) < t["min_commissioned_share"]
            or float(slot["fill_rate"]) < t["min_fill"]
            or slot["n_bookings"] < t["min_bookings"]):
        return None
    # Release capped seats before departure.
    return {
        "action_type": "set_quota",
        "payload": {"cap_pct": t.get("cap_pct", 0.4),
                    "release_days_before": t.get("release_days_before", 5)},
        "evidence": {"commissioned_share": float(share), "fill_rate": slot["fill_rate"],
                     "n_bookings": slot["n_bookings"]},
    }


def _underpriced(slot: dict, t: dict) -> dict | None:
    dts = slot.get("days_to_sellout")
    if dts is None:
        return None
    if (float(slot["fill_rate"]) < t["min_fill"]
            or float(dts) < t["min_days_before_sellout"]
            or slot["n_bookings"] < t["min_bookings"]):
        return None
    return {
        "action_type": "assign_price_list",
        "payload": {"target_kind": t.get("target_kind", "peak")},
        "evidence": {"fill_rate": slot["fill_rate"], "days_to_sellout": float(dts),
                     "n_bookings": slot["n_bookings"]},
    }


def _unexposed(slot: dict, t: dict, channel_count: int) -> dict | None:
    if (channel_count > t["max_channels"]
            or float(slot["fill_rate"]) > t["max_fill"]
            or slot["n_bookings"] < t["min_bookings"]):
        return None
    return {
        "action_type": "set_quota",
        "payload": {"add_channel": t.get("add_channel", "lowest_commission_unallocated"),
                    "exclude_integration_depth": t.get("exclude_integration_depth", "partial"),
                    "seats_pct_of_capacity": t.get("seats_pct_of_capacity", 20)},
        "evidence": {"channel_count": channel_count, "fill_rate": slot["fill_rate"],
                     "n_bookings": slot["n_bookings"]},
    }


def evaluate(slots: list[dict], comparable: set[tuple[str, str]],
             caution_by_experience: dict[str, str],
             channel_count_by_experience: dict[str, int],
             overrides_by_experience: dict[str, dict] | None = None) -> list[dict]:
    """Candidates for every comparable slot."""
    overrides_by_experience = overrides_by_experience or {}
    stored = _all_thresholds()
    effective: dict[str, dict] = {}
    out = []

    for s in slots:
        key = (s["weekday"], s["slot_time"])
        if key not in comparable:
            continue

        eid = s["experience_id"]
        caution = caution_by_experience.get(eid, "balanced")
        overrides = overrides_by_experience.get(eid)
        channels = channel_count_by_experience.get(eid, 0)

        if eid not in effective:
            effective[eid] = in_use(caution, overrides, stored)
        t = effective[eid]

        fired = {
            "quiet": _quiet(s, t["quiet"]),
            "dependent": _dependent(s, t["dependent"]),
            "underpriced": _underpriced(s, t["underpriced"]),
            "unexposed": _unexposed(s, t["unexposed"], channels),
        }
        for code, hit in fired.items():
            if hit:
                out.append({
                    "rule_code": code, "experience_id": eid,
                    "experience": s["experience"], "weekday": s["weekday"],
                    "slot_time": s["slot_time"], "caution": caution, **hit,
                })
    return out
