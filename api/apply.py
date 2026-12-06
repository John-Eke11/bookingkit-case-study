"""Decisions, the apply path and revert (§6). Writes happen only after an explicit decision."""
from __future__ import annotations

import psycopg
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import actions
from core import db
from core.errors import GuardrailRejection, StalePlan

router = APIRouter(prefix="/api", tags=["apply"])

REASON_CODES = {"price_too_low", "price_too_high", "wrong_slot", "channel_not_wanted",
                "already_handled", "disagree_with_reading", "other"}

# §6.1 takes the verb; plan_items.decision stores the past tense.
DECISION_STORED = {"approve": "approved", "edit": "edited", "reject": "rejected"}


class Decision(BaseModel):
    plan_item_id: str
    decision: str
    edited_payload: dict | None = None
    reason_code: str | None = None
    reason_text: str | None = None


class Decisions(BaseModel):
    plan_id: str
    decisions: list[Decision] = Field(min_length=1)


class Apply(BaseModel):
    plan_id: str
    reason: str = "approved by operator"


class Revert(BaseModel):
    audit_log_id: str
    reason: str


def _validate(d: Decision) -> None:
    if d.decision not in DECISION_STORED:
        raise HTTPException(400, {"error": "bad_decision",
                                  "detail": f"decision must be one of "
                                            f"{sorted(DECISION_STORED)}"})
    if d.decision == "reject" and not d.reason_code:
        raise HTTPException(400, {"error": "reason_required",
                                  "detail": "a rejection requires a reason_code"})
    if d.reason_code and d.reason_code not in REASON_CODES:
        raise HTTPException(400, {"error": "bad_reason_code",
                                  "detail": f"reason_code must be one of "
                                            f"{sorted(REASON_CODES)}"})
    if d.decision == "edit" and not d.edited_payload:
        raise HTTPException(400, {"error": "payload_required",
                                  "detail": "an edit requires an edited_payload"})


@router.post("/decisions")
def record_decisions(body: Decisions) -> dict:
    """A rejection is data: decisions are recorded whether or not the plan is applied."""
    for d in body.decisions:
        _validate(d)

    ids = [d.plan_item_id for d in body.decisions]
    known = {str(r["id"]) for r in db.query(
        """select id from spreeblick.plan_items
            where plan_id = %(p)s::uuid and id = any(%(i)s::uuid[])""",
        {"p": body.plan_id, "i": ids})}
    unknown = sorted(set(ids) - known)
    if unknown:
        raise HTTPException(404, {"error": "unknown_plan_items", "detail": unknown})

    with db.transaction() as write:
        for d in body.decisions:
            write(
                """update spreeblick.plan_items
                      set decision = %(d)s, reason_code = %(rc)s, reason_text = %(rt)s,
                          final_payload = coalesce(%(fp)s::jsonb, proposed_payload)
                    where id = %(i)s::uuid""",
                {"d": DECISION_STORED[d.decision], "rc": d.reason_code,
                 "rt": d.reason_text,
                 "fp": db.json_dumps(d.edited_payload) if d.edited_payload else None,
                 "i": d.plan_item_id})

    return {"plan_id": body.plan_id, "recorded": len(body.decisions)}


def _pending_items(plan_id: str) -> list[dict]:
    return db.query(
        """select pi.id, pi.experience_id, pi.action_type, pi.rule_code,
                  coalesce(pi.final_payload, pi.proposed_payload) as payload,
                  pi.decision, p.target_month
             from spreeblick.plan_items pi
             join spreeblick.plans p on p.id = pi.plan_id
            where pi.plan_id = %(p)s::uuid and pi.decision in ('approved', 'edited')
              and not exists (select 1 from spreeblick.audit_log al
                               where al.plan_item_id = pi.id and al.reverted_at is null)
            order by pi.experience_id""",
        {"p": plan_id})


def _is_stale(item: dict) -> str | None:
    """§6.3: read the current state, compare it to what the plan assumed, refuse if moved."""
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
    return None


@router.post("/apply-plan")
def apply_plan(body: Apply) -> dict:
    """Applies each approved item on its own. One refusal does not block the rest.

    One apply per plan at a time: a second call waits, then finds the items already
    applied. The unique index on audit_log refuses a second live apply of an item even
    if the lock is bypassed.
    """
    with db.advisory_lock("apply_plan", body.plan_id):
        return _apply_pending(body)


def _apply_pending(body: Apply) -> dict:
    items = _pending_items(body.plan_id)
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
    """Available at any time, future dates only (§6.4)."""
    if not body.reason.strip():
        raise HTTPException(400, {"error": "reason_required",
                                  "detail": "a revert requires a reason"})
    return {"audit_log_id": body.audit_log_id, **actions.revert_action(
        body.audit_log_id, body.reason)}


@router.get("/audit-log")
def audit_log(plan_id: str | None = None, limit: int = 100) -> dict:
    rows = db.query(
        """select al.id, al.plan_item_id, al.actor, al.action, al.payload_before,
                  al.payload_after, al.applied_at, al.reverted_at, al.revert_reason
             from spreeblick.audit_log al
             left join spreeblick.plan_items pi on pi.id = al.plan_item_id
            where %(p)s::uuid is null or pi.plan_id = %(p)s::uuid
            order by al.applied_at desc limit %(l)s""",
        {"p": plan_id, "l": min(limit, 500)})
    return {"rows": rows, "total": len(rows)}
