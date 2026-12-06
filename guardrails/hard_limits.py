"""The rejection function. Hard limits a candidate or an edited payload must clear."""
from core import db
from rules import caution as caution_mod

PRICE_ACTIONS = {"assign_price_list"}


def _price(experience_id: str, kind: str) -> dict | None:
    return db.query_one(
        """select max(case when p.entry_unit = 'ADULT' then p.value end) as adult,
                  max(case when p.entry_unit = 'CHILD' then p.value end) as child
             from spreeblick.price_lists pl
             join spreeblick.prices p on p.price_list_id = pl.id
            where pl.experience_id = %(e)s::uuid and pl.kind = %(k)s""",
        {"e": experience_id, "k": kind},
    )


def _limits(experience_id: str) -> dict:
    return db.query_one(
        """select floor_price, max_move_pct, caution, excluded_from_automation,
                  operating_months, max_participants
             from spreeblick.experiences where id = %(e)s::uuid""",
        {"e": experience_id},
    )


def _booking_counts(evidence) -> list[int]:
    """n_bookings from a slot finding (dict) or a rolled-up one (list of dicts)."""
    if isinstance(evidence, dict):
        n = evidence.get("n_bookings")
        return [n] if n is not None else []
    if isinstance(evidence, list):
        return [e["n_bookings"] for e in evidence
                if isinstance(e, dict) and e.get("n_bookings") is not None]
    return []


def _reject(name: str, explanation: str) -> dict:
    return {"ok": False, "rejected_by": name, "explanation": explanation}


def apply_guardrails(candidate: dict, target_month: int,
                     has_bookings: bool = False) -> dict:
    """Return {ok: True, action} or {ok: False, rejected_by, explanation}."""
    eid = candidate["experience_id"]
    lim = _limits(eid)
    if lim is None:
        return _reject("experience_exists", f"no experience {eid}")

    # 6 — excluded_from_automation
    if lim["excluded_from_automation"]:
        return _reject("excluded_from_automation",
                       "the operator has excluded this experience from automation")

    # 5 — operating_months
    if target_month not in (lim["operating_months"] or []):
        return _reject("operating_months",
                       f"month {target_month} is not in this experience's operating months")

    # 7 — a date with bookings may be repriced but not moved or cancelled
    if has_bookings and candidate["action_type"] == "move_time":
        return _reject("has_bookings", "this date already has bookings, so it cannot be moved")

    if candidate["action_type"] in PRICE_ACTIONS:
        kind = candidate["payload"]["target_kind"]
        target, standard = _price(eid, kind), _price(eid, "standard")
        if not target or target["adult"] is None:
            return _reject("price_list_exists", f"no {kind} price list for this experience")

        after, before = float(target["adult"]), float(standard["adult"])

        # 1 — floor price
        floor = float(lim["floor_price"])
        if after < floor:
            return _reject("floor_price",
                           f"EUR {after:.2f} is below the EUR {floor:.2f} floor")

        # 2 — maximum move, scaled by the caution share
        # Compared at the precision it is reported in, so a move exactly at the limit is
        # not pushed over it by floating-point error.
        allowed = round(float(lim["max_move_pct"]) * caution_mod.move_share(lim["caution"]), 2)
        move = round((after / before - 1) * 100, 2)
        if abs(move) > allowed:
            return _reject("max_move_pct",
                           f"{move:+.2f}% exceeds the {allowed:.2f}% allowed at "
                           f"'{lim['caution']}'")

        return {"ok": True, "action": {**candidate,
                "payload": {**candidate["payload"], "price_before": before,
                            "price_after": after, "move_pct": move}}}

    # 3 — sample size, re-asserted here for an edited payload. A rolled-up finding's
    # evidence is a list of per-slot dicts, so the weakest slot has to clear the bar.
    counts = _booking_counts(candidate.get("evidence"))
    if counts:
        from rules.performance import thresholds
        stored = float(thresholds(candidate["rule_code"]).get("min_bookings", 0))
        if min(counts) < stored:
            return _reject("min_bookings",
                           f"{min(counts)} bookings is below the stored minimum "
                           f"of {stored:.0f}")

    return {"ok": True, "action": candidate}
