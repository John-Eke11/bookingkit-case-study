"""Caution level applied to rule thresholds."""

# Threshold factor per caution level.
K = {"conservative": 1.25, "balanced": 1.0, "aggressive": 0.85}

# Sample-size factor per caution level.
MIN_BOOKINGS_FACTOR = {"conservative": 1.5, "balanced": 1.0, "aggressive": 1.0}

# Share of max_move_pct a proposal may use.
MOVE_SHARE = {"conservative": 0.5, "balanced": 1.0, "aggressive": 1.0}

ADJUSTABLE = (
    "max_ratio_to_peer_avg", "min_commissioned_share",
    "min_fill", "max_fill", "min_days_before_sellout",
)


def apply(thresholds: dict, caution: str) -> dict:
    """Scale the comparative thresholds for a caution level."""
    k = K.get(caution, 1.0)
    out = dict(thresholds)

    for name in ADJUSTABLE:
        if name not in out:
            continue
        value = float(out[name])
        out[name] = value * k if name.startswith("min_") else value / k
        # A share can't pass 100%: at most, a departure must sell out.
        if name.startswith("min_") and "days" not in name:
            out[name] = min(out[name], 1.0)

    if "min_bookings" in out:
        stored = float(out["min_bookings"])
        # Never below the stored value.
        out["min_bookings"] = max(stored, stored * MIN_BOOKINGS_FACTOR.get(caution, 1.0))

    return out


def move_share(caution: str) -> float:
    return MOVE_SHARE.get(caution, 1.0)
