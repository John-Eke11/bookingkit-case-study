"""Write her edits, rejections and thumbs-downs as candidate eval cases, for review.

    python -m scripts.export_feedback [path]     default: evals/candidates/feedback.json

Each case carries what she judged and her reason. They are candidates: a person reads each
one and decides what the system should have done before it joins an eval set.
"""
import json
import sys
from pathlib import Path

from core import db

DEFAULT = Path(__file__).parent.parent / "evals" / "candidates" / "feedback.json"


def cases() -> list[dict]:
    items = db.query(
        """select f.kind, f.reason_code, f.reason_text, f.payload_before, f.payload_after,
                  f.created_at, p.target_month, e.title as experience, pi.rule_code,
                  pi.action_type, pi.proposed_payload, pi.reasoning
             from spreeblick.feedback f
             join spreeblick.plans p on p.id = f.plan_id
             join spreeblick.plan_items pi on pi.id = f.plan_item_id
             join spreeblick.experiences e on e.id = pi.experience_id
            where f.kind in ('edited', 'rejected')
            order by f.created_at""")
    insights = db.query(
        """select f.kind, f.reason_code, f.reason_text, f.created_at, p.target_month,
                  e.title as experience, pin.metric, pin.values, pin.narrative,
                  pin.grounding_status
             from spreeblick.feedback f
             join spreeblick.plans p on p.id = f.plan_id
             join spreeblick.plan_insights pin on pin.id = f.plan_insight_id
             join spreeblick.experiences e on e.id = pin.experience_id
            where f.kind = 'thumbs_down'
            order by f.created_at""")
    return ([{"for": "planner_and_reviewer", **r} for r in items]
            + [{"for": "insights_and_grounder", **r} for r in insights])


if __name__ == "__main__":
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT
    try:
        out = cases()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(out, indent=2, default=str))
        print(f"wrote {len(out)} candidate cases to {path}")
    finally:
        db.close_pool()
