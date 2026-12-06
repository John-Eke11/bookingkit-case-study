"""The 16 metric bundles a plan reads: 4 experiences x 4 metrics."""
from __future__ import annotations

# Metric -> (rule, figures it reads).
METRICS = {
    "fill_vs_peer": ("quiet", ("weekday", "slot_time", "fill_rate",
                               "peer_mean_fill_rate_within_experience", "n_bookings")),
    "commissioned_share": ("dependent", ("weekday", "slot_time", "commissioned_share",
                                         "fill_rate", "n_bookings")),
    "sellout_lead": ("underpriced", ("weekday", "slot_time", "days_to_sellout",
                                     "fill_rate", "n_bookings")),
    "channel_exposure": ("unexposed", ("weekday", "slot_time", "channel_count",
                                       "fill_rate", "n_bookings")),
}

def _figures(slots: list[dict], fields: tuple[str, ...]) -> list[dict]:
    return [{f: s.get(f) for f in fields if s.get(f) is not None} for s in slots]


def jobs_for(plan: dict) -> list[tuple]:
    """The metric bundles for a plan."""
    by_exp: dict = {}
    for s in plan["slots"]:
        by_exp.setdefault(s["experience_id"], []).append(s)
    exp_metrics = {m["experience_id"]: m for m in plan["experience_metrics"]}

    jobs = []
    for e in plan["experiences"]:
        slots = by_exp.get(e["id"], [])
        comparable = set(plan["gates"][e["id"]]["matched"])
        slots = [s for s in slots if (s["weekday"], s["slot_time"]) in comparable]
        if not slots:
            continue
        for metric, (_rule, fields) in METRICS.items():
            n_channels = exp_metrics.get(e["id"], {}).get("channel_count")
            enriched = ([{**s_, "channel_count": n_channels} for s_ in slots]
                        if metric == "channel_exposure" else slots)
            figures = _figures(enriched, fields)
            extra = ({"channel_count": n_channels,
                      "channels": exp_metrics.get(e["id"], {}).get("channels")}
                     if metric == "channel_exposure" else {})
            sources = ([{"experience": e["title"], "metric": metric}]
                       + figures + ([extra] if extra else []))
            jobs.append((e, metric, figures, extra, sources))
    return jobs
