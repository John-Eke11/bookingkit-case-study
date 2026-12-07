"""Manage an experience: its details, its price lists and its seats per channel."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from actions.base import _log
from core import config, db
from rules import caution, season

router = APIRouter(prefix="/api", tags=["manage"])

KINDS = ("standard", "off_peak", "peak")
UNITS = {"adult": "ADULT", "child": "CHILD"}
DETAILS = {
    "title": "text", "duration_min": (15, 1440), "max_participants": (1, 500),
    "min_participants": (1, 500), "operating_months": "months",
}
READ_ONLY = {"timezone": "each experience keeps the time zone it was created with"}


def _experience(q, experience_id: str) -> dict:
    rows = q("""select id, title, duration_min, max_participants, min_participants,
                       operating_months, timezone, floor_price, max_move_pct, caution
                  from spreeblick.experiences where id = %(e)s::uuid""", {"e": experience_id})
    if not rows:
        raise HTTPException(404, {"error": "experience_not_found"})
    return rows[0]


def _prices(q, experience_id: str) -> dict[str, dict]:
    """{kind: {id, label, adult, child}}."""
    out: dict = {}
    for r in q("""select pl.id, pl.kind, pl.label, p.entry_unit, p.value
                    from spreeblick.price_lists pl
                    join spreeblick.prices p on p.price_list_id = pl.id
                   where pl.experience_id = %(e)s::uuid""", {"e": experience_id}):
        row = out.setdefault(r["kind"], {"id": str(r["id"]), "label": r["label"]})
        row[r["entry_unit"].lower()] = float(r["value"])
    return out


def _standing(q, experience_id: str) -> dict[str, int]:
    """{channel_id: seats} for the experience's standing allocations."""
    return {str(r["channel_id"]): r["quota_seats"] for r in q(
        """select channel_id, quota_seats from spreeblick.channel_allocations
            where experience_id = %(e)s::uuid and date_id is null""", {"e": experience_id})}


def _channels(q) -> list[dict]:
    return q("""select id, name, kind, commission_pct, integration_depth, active
                  from spreeblick.channels where vendor_id = %(vendor)s::uuid
                 order by commission_pct, name""", db.VENDOR)


def _proposal_note(kind: str, prices: dict, exp: dict) -> str | None:
    """Why plans won't propose this price list, if they won't."""
    if kind == "standard" or kind not in prices or "standard" not in prices:
        return None
    adult, base = prices[kind]["adult"], prices["standard"]["adult"]
    label = kind.replace("_", "-")
    if adult < float(exp["floor_price"]):
        return (f"The {label} adult price is below your EUR {float(exp['floor_price']):.2f} "
                f"floor price, so plans won't propose it.")
    allowed = round(float(exp["max_move_pct"]) * caution.move_share(exp["caution"]), 2)
    move = round((adult / base - 1) * 100, 2)
    if abs(move) > allowed:
        return (f"The {label} adult price is {abs(move):g}% {'above' if move > 0 else 'below'} "
                f"your standard price, more than the {allowed:g}% your plans may move a "
                f"price, so plans won't propose it.")
    return None


def _partial_note(channels: list[dict], standing: dict[str, int]) -> str | None:
    partial = [c["name"] for c in channels
               if str(c["id"]) in standing and c["integration_depth"] == "partial"]
    if not partial:
        return None
    names = " and ".join(partial)
    return (f"Partly integrated: price changes made here don't reach {names}. "
            f"Update them in the {names} extranet.")


def _read(q, experience_id: str) -> dict:
    exp = _experience(q, experience_id)
    prices = _prices(q, experience_id)
    standing = _standing(q, experience_id)
    channels = _channels(q)
    smap = season.season_map(experience_id)
    months = season.bands_by_month(experience_id)
    plan_year = config.YEARS[1]
    used = {r["kind"]: r["n"] for r in q(
        """select pl.kind, count(*)::int as n from spreeblick.dates d
             join spreeblick.price_lists pl on pl.id = d.price_list_id
            where d.experience_id = %(e)s::uuid and extract(year from d.start_at) = %(y)s
            group by pl.kind""", {"e": experience_id, "y": plan_year})}

    allocated = sum(standing.values())
    return {
        "experience_id": exp["id"],
        "details": {k: exp[k] for k in ("title", "duration_min", "max_participants",
                                        "min_participants", "operating_months", "timezone")},
        "limits": {"floor_price": float(exp["floor_price"]),
                   "max_move_pct": float(exp["max_move_pct"]), "caution": exp["caution"]},
        "season_map": smap,
        "price_lists": [{
            "kind": kind, "label": prices[kind]["label"],
            "adult": prices[kind].get("adult"), "child": prices[kind].get("child"),
            "bands": sorted(b for b, k in smap.items() if k == kind),
            "months": [m for m, b in months.items() if smap.get(b) == kind],
            "appointments": used.get(kind, 0),
            "note": _proposal_note(kind, prices, exp),
        } for kind in KINDS if kind in prices],
        "price_note": _partial_note(channels, standing),
        "channels": [{
            "channel_id": c["id"], "name": c["name"], "kind": c["kind"],
            "commission_pct": float(c["commission_pct"]),
            "integration_depth": c["integration_depth"], "active": c["active"],
            "quota_seats": standing.get(str(c["id"])),
        } for c in channels],
        "seats": {"capacity": exp["max_participants"], "allocated": allocated,
                  "unallocated": exp["max_participants"] - allocated},
    }


@router.get("/experiences/manage")
def read_manage(experience_id: str = Query(...)) -> dict:
    return _read(db.query, experience_id)


class Seats(BaseModel):
    channel_id: str
    quota_seats: int


class ManageEdit(BaseModel):
    experience_id: str
    details: dict | None = None
    prices: dict[str, dict] | None = None
    channels: list[Seats] | None = None


def _detail_problems(details: dict, exp: dict) -> tuple[dict, list[dict]]:
    clean, problems = {}, []

    def bad(field, error, detail=None):
        problems.append({"field": f"details.{field}", "error": error,
                         **({"detail": detail} if detail else {})})

    for field, value in details.items():
        if field in READ_ONLY:
            bad(field, "read_only_field", READ_ONLY[field])
        elif field not in DETAILS:
            bad(field, "unknown_field")
        elif DETAILS[field] == "text":
            text = (value or "").strip() if isinstance(value, str) else None
            if not text or len(text) > 80:
                bad(field, "bad_length", "a title is required, 1 to 80 characters")
            else:
                clean[field] = text
        elif DETAILS[field] == "months":
            if (not isinstance(value, list) or not value
                    or not all(isinstance(m, int) and 1 <= m <= 12 for m in value)):
                bad(field, "bad_months", "at least one month, each from 1 to 12")
            else:
                clean[field] = sorted(set(value))
        else:
            lo, hi = DETAILS[field]
            if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
                bad(field, "out_of_range", f"a whole number from {lo} to {hi}")
            else:
                clean[field] = value

    lo = clean.get("min_participants", exp["min_participants"])
    hi = clean.get("max_participants", exp["max_participants"])
    if lo > hi and not any(p["field"].endswith("_participants") for p in problems):
        bad("min_participants", "above_max",
            f"the minimum ({lo}) can't be more than the maximum ({hi})")
    return clean, problems


def _price_problems(prices: dict, current: dict, exp: dict) -> tuple[dict, list[dict]]:
    clean, problems = {}, []
    floor = float(exp["floor_price"])
    for kind, units in prices.items():
        if kind not in current:
            problems.append({"field": f"prices.{kind}", "error": "unknown_price_list"})
            continue
        for unit, value in (units or {}).items():
            field = f"prices.{kind}.{unit}"
            if unit not in UNITS:
                problems.append({"field": field, "error": "unknown_field"})
            elif (not isinstance(value, (int, float)) or isinstance(value, bool)
                  or not 0 < value <= 10000):
                problems.append({"field": field, "error": "out_of_range",
                                 "detail": "a price above EUR 0 and up to EUR 10,000"})
            elif unit == "adult" and value < floor:
                problems.append({"field": field, "error": "below_floor",
                                 "detail": f"EUR {value:.2f} is below your EUR {floor:.2f} "
                                           f"floor price"})
            else:
                clean.setdefault(kind, {})[unit] = round(float(value), 2)
    return clean, problems


def _seat_problems(seats: list[Seats], standing: dict[str, int], channels: list[dict],
                   capacity: int) -> tuple[dict[str, int], list[dict]]:
    by_id = {str(c["id"]): c for c in channels}
    clean, problems = {}, []
    for s in seats:
        field = f"channels.{s.channel_id}"
        c = by_id.get(s.channel_id)
        if c is None:
            problems.append({"field": field, "error": "unknown_channel"})
        elif s.channel_id in clean:
            problems.append({"field": field, "error": "listed_twice"})
        elif s.quota_seats < 1:
            problems.append({"field": field, "error": "out_of_range",
                             "detail": "at least 1 seat; leave the channel out to remove it"})
        elif not c["active"] and s.channel_id not in standing:
            problems.append({"field": field, "error": "channel_switched_off",
                             "detail": f"{c['name']} is switched off in your profile"})
        else:
            clean[s.channel_id] = s.quota_seats
    if not seats:
        problems.append({"field": "channels", "error": "no_channel",
                         "detail": "an experience needs at least one channel to sell through"})
    total = sum(clean.values())
    if total > capacity:
        problems.append({"field": "channels", "error": "over_capacity",
                         "detail": f"{total} seats allocated for {capacity} places"})
    return clean, problems


def _overlay_problems(q, experience_id: str, standing: dict[str, int], old_capacity: int,
                      capacity: int) -> list[dict]:
    """Appointments whose seats, after a plan's per-appointment changes, would pass capacity."""
    rows = q("""select d.id, d.capacity, ca.channel_id, ca.quota_seats,
                       (d.start_at at time zone e.timezone)::date as local_date
                  from spreeblick.dates d
                  join spreeblick.experiences e on e.id = d.experience_id
                  join lateral (select distinct on (channel_id) channel_id, quota_seats
                                  from spreeblick.channel_allocations
                                 where date_id = d.id
                                 order by channel_id, created_at desc) ca on true
                 where d.experience_id = %(e)s::uuid""", {"e": experience_id})
    dates: dict = {}
    for r in rows:
        d = dates.setdefault(r["id"], {"local_date": r["local_date"], "seats": dict(standing),
                                       "capacity": capacity if r["capacity"] == old_capacity
                                       else r["capacity"]})
        d["seats"][str(r["channel_id"])] = r["quota_seats"]
    over = sorted(d["local_date"] for d in dates.values()
                  if sum(d["seats"].values()) > d["capacity"])
    if not over:
        return []
    return [{"field": "channels", "error": "appointment_over_capacity",
             "detail": f"with the seat changes your plans made, {len(over)} appointment"
                       f"{'s' if len(over) > 1 else ''} would have more seats than places, "
                       f"the first on {over[0]}"}]


@router.patch("/experiences/manage")
def edit_manage(body: ManageEdit) -> dict:
    """All-or-nothing: every field is checked before anything is written."""
    eid = body.experience_id
    exp = _experience(db.query, eid)
    current_prices = _prices(db.query, eid)
    standing = _standing(db.query, eid)
    channels = _channels(db.query)

    details, problems = _detail_problems(body.details or {}, exp)
    prices, more = _price_problems(body.prices or {}, current_prices, exp)
    problems += more

    capacity = details.get("max_participants", exp["max_participants"])
    seats = standing
    if body.channels is not None:
        seats, more = _seat_problems(body.channels, standing, channels, capacity)
        problems += more
    elif sum(standing.values()) > capacity:
        problems.append({"field": "details.max_participants", "error": "below_allocated",
                         "detail": f"{sum(standing.values())} seats are allocated to channels; "
                                   f"lower them first"})
    if not problems and (body.channels is not None or capacity != exp["max_participants"]):
        problems += _overlay_problems(db.query, eid, seats, exp["max_participants"], capacity)

    if problems:
        raise HTTPException(400, {"error": "invalid_experience", "fields": problems})

    names = {str(c["id"]): c["name"] for c in channels}
    with db.transaction() as write:
        changed = [{"field": k, "from": exp[k], "to": v}
                   for k, v in details.items() if exp[k] != v]
        if changed:
            sets = ", ".join(f"{c['field']} = %({c['field']})s" for c in changed)
            write(f"update spreeblick.experiences set {sets} where id = %(e)s::uuid",
                  {**{c["field"]: c["to"] for c in changed}, "e": eid})
            if capacity != exp["max_participants"]:
                # Planned appointments still at the old size follow the new one.
                write("""update spreeblick.dates set capacity = %(new)s
                          where experience_id = %(e)s::uuid and capacity = %(old)s
                            and extract(year from start_at) = %(y)s""",
                      {"new": capacity, "old": exp["max_participants"], "e": eid,
                       "y": config.YEARS[1]})
            _log(write, plan_item_id=None, action="edit_experience",
                 before={k: exp[k] for k in details},
                 after={"experience_id": eid, "changes": changed})

        price_changes = [{"kind": kind, "unit": unit, "from": current_prices[kind].get(unit),
                          "to": value}
                         for kind, units in prices.items() for unit, value in units.items()
                         if current_prices[kind].get(unit) != value]
        for c in price_changes:
            write("""update spreeblick.prices set value = %(v)s
                      where price_list_id = %(pl)s::uuid and entry_unit = %(u)s""",
                  {"v": c["to"], "pl": current_prices[c["kind"]]["id"], "u": UNITS[c["unit"]]})
        if price_changes:
            _log(write, plan_item_id=None, action="edit_prices",
                 before={k: {u: v for u, v in current_prices[k].items() if u in UNITS}
                         for k in prices},
                 after={"experience_id": eid, "changes": price_changes})

        seat_changes = [{"channel_id": cid, "channel": names[cid], "from": standing.get(cid),
                         "to": seats.get(cid)}
                        for cid in sorted(set(standing) | set(seats), key=names.get)
                        if standing.get(cid) != seats.get(cid)]
        for c in seat_changes:
            params = {"e": eid, "c": c["channel_id"], "q": c["to"]}
            if c["to"] is None:
                write("""delete from spreeblick.channel_allocations
                          where experience_id = %(e)s::uuid and channel_id = %(c)s::uuid
                            and date_id is null""", params)
            elif c["from"] is None:
                write("""insert into spreeblick.channel_allocations
                           (experience_id, channel_id, quota_seats, valid_from)
                         values (%(e)s::uuid, %(c)s::uuid, %(q)s, current_date)""", params)
            else:
                write("""update spreeblick.channel_allocations set quota_seats = %(q)s
                          where experience_id = %(e)s::uuid and channel_id = %(c)s::uuid
                            and date_id is null""", params)
        if seat_changes:
            _log(write, plan_item_id=None, action="edit_channel_seats",
                 before={names[k]: v for k, v in standing.items()},
                 after={"experience_id": eid, "changes": seat_changes})

        out = _read(write, eid)

    notes = [p["note"] for p in out["price_lists"] if p["kind"] in prices and p["note"]]
    if price_changes and out["price_note"]:
        notes.append(out["price_note"])
    return {**out, "warnings": notes}
