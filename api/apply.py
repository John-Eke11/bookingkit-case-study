"""Apply approved items and undo applied changes."""
from __future__ import annotations

import psycopg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import actions
from core import db
from core.errors import GuardrailRejection, StalePlan
from rules import season

router = APIRouter(prefix="/api", tags=["apply"])

class Apply(BaseModel):
    plan_id: str
    # Only these items; all approved items on the plan when omitted.
    plan_item_ids: list[str] | None = None
    reason: str = "approved by operator"


class Revert(BaseModel):
    audit_log_id: str
    reason: str


def _pending_items(plan_id: str, item_ids: list[str] | None = None) -> list[dict]:
    return db.query(
        """select pi.id, pi.experience_id, pi.action_type, pi.rule_code,
                  coalesce(pi.final_payload, pi.proposed_payload) as payload,
                  pi.decision, p.target_month
             from spreeblick.plan_items pi
             join spreeblick.plans p on p.id = pi.plan_id
            where pi.plan_id = %(p)s::uuid and pi.decision in ('approved', 'edited')
              and (%(i)s::uuid[] is null or pi.id = any(%(i)s::uuid[]))
              and not exists (select 1 from spreeblick.audit_log al
                               where al.plan_item_id = pi.id and al.action <> 'revert'
                                 and al.reverted_at is null)
            order by pi.experience_id""",
        {"p": plan_id, "i": item_ids})


def _is_stale(item: dict) -> str | None:
    """Refuse an item whose configuration changed since it was planned."""
    expected = (item["payload"] or {}).get("expected_before")
    if not expected:
        return None
    if "price_lists" in expected:
        now = sorted({r["kind"] for r in db.query(
            """select distinct pl.kind from spreeblick.dates d
                 join spreeblick.price_lists pl on pl.id = d.price_list_id
                where d.id = any(%(d)s::uuid[])""",
            {"d": (item["payload"] or {}).get("date_ids") or []})})
        was = sorted(expected["price_lists"])
        if now and was and now != was:
            return f"price lists are now {now}; the plan assumed {was}"
    if "prices" in expected:
        now_prices = season.adult_prices(item["experience_id"])
        kinds = {(item["payload"] or {}).get("target_kind"), *expected.get("price_lists", [])}
        changed = sorted(k for k in kinds if k and k in expected["prices"]
                         and float(expected["prices"][k]) != now_prices.get(k))
        if changed:
            return "prices changed since this plan was made: " + ", ".join(
                f"{k.replace('_', '-')} EUR {float(expected['prices'][k]):.2f} is now "
                f"EUR {now_prices.get(k, 0):.2f}" for k in changed)
    if "allocations" in expected:
        now_alloc = db.query(
            """select c.name, ca.quota_seats from spreeblick.channel_allocations ca
                 join spreeblick.channels c on c.id = ca.channel_id
                where ca.experience_id = %(e)s::uuid and ca.date_id is null
                order by c.name""", {"e": item["experience_id"]})
        if now_alloc != expected["allocations"]:
            return "channel seats for this experience changed since this plan was made"
    return None


@router.post("/apply-plan")
def apply_plan(body: Apply) -> dict:
    """Apply each approved item, one plan at a time."""
    with db.advisory_lock("apply_plan", body.plan_id):
        return _apply_pending(body)


def _apply_pending(body: Apply) -> dict:
    items = _pending_items(body.plan_id, body.plan_item_ids)
    if not items:
        raise HTTPException(409, {
            "error": "nothing_to_apply",
            "detail": "no plan item on this plan is approved or edited and unapplied"})

    applied, refused = [], []
    for item in items:
        stale = _is_stale(item)
        if stale:
            refused.append({"plan_item_id": str(item["id"]), "reason": "stale_plan",
                            "detail": stale})
            continue
        try:
            out = actions.command_for(item, body.reason).apply()
        except GuardrailRejection as e:
            refused.append({"plan_item_id": str(item["id"]), "reason": e.code,
                            "rejected_by": e.rejected_by, "detail": e.explanation})
        except StalePlan as e:
            refused.append({"plan_item_id": str(item["id"]), "reason": e.code,
                            "detail": str(e)})
        except psycopg.errors.UniqueViolation:
            refused.append({"plan_item_id": str(item["id"]), "reason": "already_applied",
                            "detail": "this item already has a live applied change"})
        else:
            applied.append({"plan_item_id": str(item["id"]),
                            "action": item["action_type"], **out})

    return {"plan_id": body.plan_id, "applied": applied, "refused": refused}


@router.post("/revert-action")
def revert(body: Revert) -> dict:
    """Revert an applied action for future dates."""
    if not body.reason.strip():
        raise HTTPException(400, {"error": "reason_required",
                                  "detail": "a revert requires a reason"})
    return {"audit_log_id": body.audit_log_id, **actions.revert_action(
        body.audit_log_id, body.reason)}
