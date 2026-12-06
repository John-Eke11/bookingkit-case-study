"""The 16 plan readings: 4 experiences x 4 metrics, each grounded before it is kept."""
from __future__ import annotations

import pathlib
from concurrent.futures import ThreadPoolExecutor

import bedrock
import config

PROMPTS = pathlib.Path(__file__).parent.parent / "prompts"

# One per rule. plan_insights.metric is NOT NULL, so these names are the contract.
METRICS = {
    "fill_vs_peer": ("quiet", ("weekday", "slot_time", "fill_rate",
                               "peer_mean_fill_rate_within_experience", "n_bookings")),
    "commissioned_share": ("dependent", ("weekday", "slot_time", "commissioned_share",
                                         "fill_rate", "n_bookings")),
    "sellout_lead": ("underpriced", ("weekday", "slot_time", "days_to_sellout",
                                     "fill_rate", "n_bookings")),
    # channel_count belongs in the per-slot figures: without it the reading described
    # fill and said nothing about exposure, and the planner reasoned about channels from
    # the commissioned_share insight instead.
    "channel_exposure": ("unexposed", ("weekday", "slot_time", "channel_count",
                                       "fill_rate", "n_bookings")),
}

READER_SCHEMA = {
    "type": "object",
    "properties": {
        "reasoning": {"type": "string"},
        "figures_used": {"type": "object"},
        "reading": {"type": "string"},
    },
    "required": ["reasoning", "figures_used", "reading"],
}

# Verdict first: measured at one case in 28 against 3.2x the output tokens (eval/run.py).
GROUNDER_SCHEMA = {
    "type": "object",
    "properties": {
        "pass": {"type": "boolean"},
        "offending": {"type": ["string", "null"]},
        "why": {"type": ["string", "null"]},
    },
    "required": ["pass", "offending", "why"],
}


def _figures(slots: list[dict], fields: tuple[str, ...]) -> list[dict]:
    return [{f: s.get(f) for f in fields if s.get(f) is not None} for s in slots]


def _reading(metric: str, experience: str, figures: list[dict],
             extra: dict, run_id: str | None) -> dict:
    system = (PROMPTS / "reader-plan.md").read_text()
    user = (f"METRIC_NAME: {metric}\nEXPERIENCE: {experience}\n"
            f"CONTEXT: {extra}\nFIGURES (one entry per departure slot): {figures}")
    return bedrock.converse("reader", system, user, READER_SCHEMA,
                            max_tokens=900, workflow="plan", ref_id=run_id)


def _grounded(reading: str, figures_used: dict, sources: list[dict],
              run_id: str | None) -> dict:
    # sources must carry every dimension the reader was given, the experience name
    # included. Omitting it made the grounder correctly reject a correct reading.
    system = (PROMPTS / "grounder.md").read_text()
    user = (f"SOURCE_VALUES: {sources}\nFIGURES THE WRITER CLAIMS TO HAVE USED: "
            f"{figures_used}\nNARRATIVE: \"{reading}\"")
    return bedrock.converse("grounder", system, user, GROUNDER_SCHEMA,
                            max_tokens=400, workflow="plan", ref_id=run_id)


def _one(job: tuple, run_id: str | None) -> dict:
    """Read one metric, then ground it. Bounded retries with the grounder's own reason."""
    e, metric, figures, extra, sources = job
    feedback = None
    for attempt in range(config.VERIFIER_MAX_RETRIES + 1):
        try:
            r = _reading(metric, e["title"], figures, extra, run_id)
            g = _grounded(r["data"]["reading"], r["data"]["figures_used"], sources, run_id)
            if g["data"]["pass"]:
                return {"experience_id": e["id"], "experience": e["title"],
                        "metric": metric, "reading": r["data"]["reading"],
                        "figures_used": r["data"]["figures_used"],
                        "reasoning": r["data"]["reasoning"], "grounded": True,
                        "attempts": attempt + 1}
            feedback = g["data"].get("why")
        except Exception as exc:  # noqa: BLE001
            feedback = str(exc)[:120]
    return {"experience_id": e["id"], "experience": e["title"], "metric": metric,
            "reading": None, "figures_used": {}, "reasoning": feedback,
            "grounded": False, "attempts": config.VERIFIER_MAX_RETRIES + 1}


def build(plan: dict, run_id: str | None = None) -> list[dict]:
    """One insight per (experience, metric). Ungrounded readings are dropped, not shown."""
    by_exp = {}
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

    with ThreadPoolExecutor(max_workers=8) as pool:
        out = list(pool.map(lambda j: _one(j, run_id), jobs))
    return out
