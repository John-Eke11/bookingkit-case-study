"""Her decisions and ratings on a plan, kept in order, and the audit log of everything done."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core import db
from guardrails import hard_limits

router = APIRouter(prefix="/api", tags=["feedback"])

REJECT_REASONS = {"price_too_low", "price_too_high", "wrong_slot", "channel_not_wanted",
                  "already_handled", "disagree_with_reading", "other"}
EDIT_REASONS = {"price_too_low", "price_too_high", "fewer_seats", "more_seats",
                "different_timing", "other"}
INSIGHT_REASONS = {"numbers_wrong", "not_useful", "already_knew", "unclear", "other"}
PRICE_KINDS = {"standard", "off_peak", "peak"}
CAP_RANGE, DAYS_RANGE = (0.20, 0.80), (0, 30)

# API verb to stored decision.
DECISION_STORED = {"approve": "approved", "edit": "edited", "reject": "rejected"}


def _bad(error: str, detail: str, status: int = 400) -> HTTPException:
    return HTTPException(status, {"error": error, "detail": detail})


def _check_reason(code: str | None, text: str | None, allowed: set[str], what: str) -> None:
    if not code:
        raise _bad("reason_required", f"{what} needs a reason")
    if code not in allowed:
        raise _bad("bad_reason_code", f"reason_code must be one of {sorted(allowed)}")
    if code == "other" and not (text or "").strip():
        raise _bad("reason_text_required", "say why in a few words when the reason is other")


class Decision(BaseModel):
    plan_item_id: str
    decision: str
    changes: dict | None = None
    reason_code: str | None = None
    reason_text: str | None = None


class Decisions(BaseModel):
    plan_id: str
    decisions: list[Decision] = Field(min_length=1)


def _validate(d: Decision) -> None:
    if d.decision not in DECISION_STORED:
        raise _bad("bad_decision", f"decision must be one of {sorted(DECISION_STORED)}")
    if d.decision == "reject":
        _check_reason(d.reason_code, d.reason_text, REJECT_REASONS, "a rejection")
    if d.decision == "edit":
        if not d.changes:
            raise _bad("changes_required", "an edit needs the changes made")
        _check_reason(d.reason_code, d.reason_text, EDIT_REASONS, "an edit")


def _edited_payload(item: dict, changes: dict) -> dict:
    """The proposal with her changes, rebuilt and checked against the limits."""
    p = dict(item["proposed_payload"] or {})
    action = item["action_type"]
    if action == "assign_price_list":
        kind = changes.get("target_kind")
        if kind not in PRICE_KINDS:
            raise _bad("bad_change", "target_kind must be standard, off_peak or peak")
        p["target_kind"] = kind
    elif action == "set_quota" and "cap_pct" in p:
        cap = changes.get("cap_pct", p["cap_pct"])
        days = changes.get("release_days_before", p.get("release_days_before"))
        if not isinstance(cap, (int, float)) or not CAP_RANGE[0] <= cap <= CAP_RANGE[1]:
            raise _bad("bad_change", "cap_pct must be from 0.2 to 0.8")
        if not isinstance(days, int) or not DAYS_RANGE[0] <= days <= DAYS_RANGE[1]:
            raise _bad("bad_change", "release_days_before must be a whole number from 0 to 30")
        p.update(cap_pct=float(cap), release_days_before=days)
    elif action == "set_quota" and p.get("from_channel") and p.get("allocations"):
        seats = changes.get("seats")
        source = next(a for a in p["allocations"] if a["channel"] == p["from_channel"])
        total = source["quota_seats"] + p["seats"]
        if not isinstance(seats, int) or not 1 <= seats < total:
            raise _bad("bad_change", f"seats must be a whole number from 1 to {total - 1}")
        p["seats"] = seats
        p["allocations"] = [{**a, "quota_seats": total - seats if a is source else seats}
                            for a in p["allocations"]]
    else:
        raise _bad("not_editable", "this kind of recommendation can only be approved or rejected")

    month = int(str(item["target_month"])[5:7])
    verdict = hard_limits.apply_guardrails(
        {"experience_id": item["experience_id"], "action_type": action,
         "rule_code": item["rule_code"], "payload": p}, month)
    if not verdict["ok"]:
        raise _bad("edit_not_allowed", verdict["explanation"])
    return verdict["action"]["payload"]


@router.post("/decisions")
def record_decisions(body: Decisions) -> dict:
    """Record decisions; each one that changes something is added to the item's history."""
    for d in body.decisions:
        _validate(d)

    ids = [d.plan_item_id for d in body.decisions]
    items = {str(r["id"]): r for r in db.query(
        """select pi.id, pi.plan_id, pi.experience_id, pi.rule_code, pi.action_type,
                  pi.proposed_payload, pi.final_payload, pi.decision, pi.reason_code,
                  pi.reason_text, p.target_month,
                  exists (select 1 from spreeblick.audit_log al
                           where al.plan_item_id = pi.id and al.action <> 'revert'
                             and al.reverted_at is null) as applied
             from spreeblick.plan_items pi join spreeblick.plans p on p.id = pi.plan_id
            where pi.plan_id = %(p)s::uuid and pi.id = any(%(i)s::uuid[])""",
        {"p": body.plan_id, "i": ids})}
    unknown = sorted(set(ids) - set(items))
    if unknown:
        raise HTTPException(404, {"error": "unknown_plan_items", "detail": unknown})
    applied = sorted(i for i in ids if items[i]["applied"])
    if applied:
        raise HTTPException(409, {"error": "already_applied", "detail": applied,
                                  "message": "undo an applied change before deciding again"})

    out, recorded = [], 0
    with db.transaction() as write:
        for d in body.decisions:
            item = items[d.plan_item_id]
            stored = DECISION_STORED[d.decision]
            final = (_edited_payload(item, d.changes) if d.decision == "edit"
                     else item["proposed_payload"])
            code = None if d.decision == "approve" else d.reason_code
            text = None if d.decision == "approve" else ((d.reason_text or "").strip() or None)
            unchanged = (item["decision"] == stored and item["final_payload"] == final
                         and item["reason_code"] == code and item["reason_text"] == text)
            if not unchanged:
                write("""update spreeblick.plan_items
                            set decision = %(d)s, reason_code = %(rc)s, reason_text = %(rt)s,
                                final_payload = %(fp)s::jsonb
                          where id = %(i)s::uuid""",
                      {"d": stored, "rc": code, "rt": text, "fp": db.json_dumps(final),
                       "i": d.plan_item_id})
                write("""insert into spreeblick.feedback
                           (plan_id, plan_item_id, kind, reason_code, reason_text,
                            payload_before, payload_after)
                         values (%(p)s::uuid, %(i)s::uuid, %(k)s, %(rc)s, %(rt)s,
                                 %(b)s::jsonb, %(a)s::jsonb)""",
                      {"p": body.plan_id, "i": d.plan_item_id, "k": stored, "rc": code,
                       "rt": text,
                       "b": db.json_dumps(item["final_payload"] or item["proposed_payload"]),
                       "a": db.json_dumps(final)})
                recorded += 1
            out.append({"plan_item_id": d.plan_item_id, "decision": stored,
                        "final_payload": final})
    return {"plan_id": body.plan_id, "recorded": recorded, "items": out}


class Rating(BaseModel):
    plan_insight_id: str
    thumbs: str
    reason_code: str | None = None
    reason_text: str | None = None


@router.post("/insights/rating")
def rate_insight(body: Rating) -> dict:
    """Thumbs up, or thumbs down with a reason, on one piece of analysis."""
    if body.thumbs not in ("up", "down"):
        raise _bad("bad_thumbs", "thumbs must be up or down")
    if body.thumbs == "down":
        _check_reason(body.reason_code, body.reason_text, INSIGHT_REASONS, "a thumbs down")
    insight = db.query_one(
        "select id, plan_id from spreeblick.plan_insights where id = %(i)s::uuid",
        {"i": body.plan_insight_id})
    if insight is None:
        raise HTTPException(404, {"error": "insight_not_found"})
    code = body.reason_code if body.thumbs == "down" else None
    text = ((body.reason_text or "").strip() or None) if body.thumbs == "down" else None
    last = db.query_one(
        """select kind, reason_code, reason_text from spreeblick.feedback
            where plan_insight_id = %(i)s::uuid order by created_at desc limit 1""",
        {"i": body.plan_insight_id})
    kind = f"thumbs_{body.thumbs}"
    if last != {"kind": kind, "reason_code": code, "reason_text": text}:
        with db.transaction() as write:
            write("update spreeblick.plan_insights set thumbs = %(t)s where id = %(i)s::uuid",
                  {"t": body.thumbs, "i": body.plan_insight_id})
            write("""insert into spreeblick.feedback
                       (plan_id, plan_insight_id, kind, reason_code, reason_text)
                     values (%(p)s::uuid, %(i)s::uuid, %(k)s, %(rc)s, %(rt)s)""",
                  {"p": insight["plan_id"], "i": body.plan_insight_id, "k": kind,
                   "rc": code, "rt": text})
    return {"plan_insight_id": body.plan_insight_id, "thumbs": body.thumbs,
            "reason_code": code, "reason_text": text}


# --- the audit log ----------------------------------------------------------

def _kind_label(kind: str | None) -> str:
    return (kind or "").replace("_", "-")


def describe(action: str, p: dict | None) -> str:
    """One line for a recommendation, from its payload."""
    p = p or {}
    slots = ", ".join(f"{s['weekday']} {s['slot_time']}" for s in p.get("slots") or [])
    where = f" for {slots}" if slots else (
        f" on {len(p['date_ids'])} appointments" if p.get("date_ids") else "")
    if action == "assign_price_list":
        return f"{_kind_label(p.get('target_kind')).capitalize()} price list{where}"
    if action == "set_quota" and "cap_pct" in p:
        days = p.get("release_days_before")
        return (f"Cap commission channels at {round(float(p['cap_pct']) * 100)}% of their seats"
                + (f", released {days} days before" if days is not None else "") + where)
    if action == "set_quota" and p.get("from_channel"):
        return f"Move {p.get('seats')} seats from {p['from_channel']} to {p.get('add_channel')}"
    if action == "move_time":
        return f"Move to {p.get('new_start_at')}"
    return action.replace("_", " ")


def _seats(changes: list[dict]) -> str:
    def one(c):
        if c.get("from") is None:
            return f"{c['channel']} added with {c['to']} seats"
        if c.get("to") is None:
            return f"{c['channel']} removed"
        return f"{c['channel']} {c['from']} → {c['to']}"
    return "; ".join(one(c) for c in changes)


def _manual_summary(action: str, before: dict, after: dict) -> str:
    changes = after.get("changes") or []
    if action == "assign_price_list":
        return "You changed one appointment's price list"
    if action == "set_quota":
        return "You changed one appointment's seats per channel"
    if action == "move_time":
        return f"You moved an appointment to {after.get('start_at')}"
    if action == "edit_prices":
        return "You changed prices: " + "; ".join(
            f"{_kind_label(c['kind'])} {c['unit']} EUR {c['from']:.2f} → EUR {c['to']:.2f}"
            for c in changes)
    if action == "edit_channel_seats":
        return "You changed seats per channel: " + _seats(changes)
    if action == "edit_experience":
        return "You changed details: " + "; ".join(
            f"{c['field'].replace('_', ' ')} {c['from']} → {c['to']}" for c in changes)
    if action == "add_series":
        return f"You added an appointment series: {after.get('description')}"
    if action == "edit_series":
        return (f"You changed an appointment series from {after.get('from_date')}: "
                f"{after.get('description')}")
    if action == "delete_series":
        return (f"You deleted an appointment series from {after.get('from_date')}: "
                f"{before.get('description')}")
    if action == "delete_appointment":
        return f"You deleted the appointment at {before.get('start_at')}"
    if action == "add_experience":
        return f"You added an experience: {after.get('title')}"
    if action == "set_experience_status":
        return f"You made this experience {after.get('status')}"
    return "You changed your settings"


def _decision_entries() -> list[dict]:
    out = []
    for r in db.query(
        """select f.id, f.created_at, f.kind, f.reason_code, f.reason_text, f.payload_before,
                  f.payload_after, f.plan_id, p.target_month, pi.action_type, pi.proposed_payload,
                  coalesce(pi.experience_id, pin.experience_id) as experience_id,
                  pin.narrative
             from spreeblick.feedback f
             join spreeblick.plans p on p.id = f.plan_id
             left join spreeblick.plan_items pi on pi.id = f.plan_item_id
             left join spreeblick.plan_insights pin on pin.id = f.plan_insight_id"""):
        if r["kind"].startswith("thumbs"):
            helpful = r["kind"] == "thumbs_up"
            text = (r["narrative"] or "").split(". ")[0]
            entry = {"kind": "rated_helpful" if helpful else "rated_not_helpful",
                     "summary": f"You rated this analysis {'helpful' if helpful else 'not helpful'}: "
                                f"{text}"}
        else:
            proposal = describe(r["action_type"], r["proposed_payload"])
            entry = {"kind": r["kind"], "summary": {
                "approved": f"You approved: {proposal}",
                "rejected": f"You rejected: {proposal}",
                "edited": f"You edited: {proposal} → "
                          f"{describe(r['action_type'], r['payload_after'])}",
            }[r["kind"]]}
            if r["kind"] == "edited":
                entry |= {"before": r["payload_before"], "after": r["payload_after"]}
        out.append({"id": r["id"], "at": r["created_at"], "source": "you",
                    "experience_id": r["experience_id"], "plan_id": r["plan_id"],
                    "plan_month": r["target_month"], "reason_code": r["reason_code"],
                    "reason_text": r["reason_text"], "action": None, "before": None,
                    "after": None, **entry})
    return out


def _change_entries() -> list[dict]:
    out = []
    for r in db.query(
        """select al.id, al.applied_at, al.action, al.payload_before, al.payload_after,
                  al.plan_item_id, pi.action_type, pi.final_payload, pi.proposed_payload,
                  pi.experience_id as item_experience, p.id as plan_id, p.target_month
             from spreeblick.audit_log al
             left join spreeblick.plan_items pi on pi.id = al.plan_item_id
             left join spreeblick.plans p on p.id = pi.plan_id"""):
        before, after = r["payload_before"] or {}, r["payload_after"] or {}
        planned = r["plan_item_id"] is not None
        proposal = describe(r["action_type"], r["final_payload"] or r["proposed_payload"]) \
            if planned else None
        if r["action"] == "revert":
            entry = {"kind": "changed_back", "source": "you",
                     "summary": f"You changed back: {proposal}" if proposal
                     else "You changed back an earlier change"}
        elif planned:
            entry = {"kind": "applied", "source": "recommendations",
                     "summary": f"Applied from your recommendations: {proposal}"}
        else:
            entry = {"kind": "changed_by_you", "source": "you",
                     "summary": _manual_summary(r["action"], before, after)}
        out.append({"id": r["id"], "at": r["applied_at"],
                    "experience_id": r["item_experience"] or after.get("experience_id"),
                    "plan_id": r["plan_id"], "plan_month": r["target_month"],
                    "reason_code": None, "reason_text": None, "action": r["action"],
                    "before": None, "after": None, **entry})
    return out


GROUPS = {"decisions": {"approved", "edited", "rejected"},
          "ratings": {"rated_helpful", "rated_not_helpful"},
          "changes": {"applied", "changed_back", "changed_by_you"}}


@router.get("/audit-log")
def audit_log(experience_id: str | None = None, plan_id: str | None = None,
              group: str | None = None, limit: int = Query(100, ge=1, le=500),
              offset: int = Query(0, ge=0)) -> dict:
    """Her decisions, ratings and every change made, newest first."""
    if group and group not in GROUPS:
        raise _bad("bad_group", f"group must be one of {sorted(GROUPS)}")
    titles = {str(r["id"]): r["title"] for r in db.query(
        "select id, title from spreeblick.experiences")}
    rows = [e for e in _decision_entries() + _change_entries()
            if (not group or e["kind"] in GROUPS[group])
            and (not plan_id or str(e["plan_id"]) == plan_id)
            and (not experience_id or str(e["experience_id"]) == experience_id)]
    rows.sort(key=lambda e: e["at"], reverse=True)
    for e in rows:
        e["experience"] = titles.get(str(e["experience_id"]))
    return {"total": len(rows), "limit": limit, "offset": offset,
            "rows": rows[offset:offset + limit]}
