"""Two-year configuration calendar, and the per-experience limits and rule settings."""
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from core import config, db
from api import changelog
from rules import caution, comparable_slots, performance, season

router = APIRouter(prefix="/api", tags=["experiences"])

PRICE_KINDS = {"standard", "off_peak", "peak"}
BANDS = {"low", "mid", "high"}

# Ranges the operator may set.
THRESHOLD_RANGES = {
    "quiet": {"max_ratio_to_peer_avg": (0.40, 0.80)},
    "underpriced": {"min_fill": (0.85, 0.99), "min_days_before_sellout": (3, 21)},
    "dependent": {"min_commissioned_share": (0.40, 0.90), "cap_pct": (0.20, 0.80)},
    "unexposed": {"max_fill": (0.40, 0.80)},
}


def _slots(year: int, month: int, experience_id: str) -> list[dict]:
    return db.query(
        """select date_id, local_date, weekday, slot_time, capacity, price_list,
                  seats_sold, fill_rate, net_revenue,
                  (select d.series_id from spreeblick.dates d where d.id = date_id) as series_id
             from spreeblick.history
            where experience_id = %(e)s::uuid
              and extract(year from local_date) = %(y)s
              and extract(month from local_date) = %(m)s
            order by local_date, slot_time""",
        {"e": experience_id, "y": year, "m": month},
    )


def prices() -> dict[str, dict]:
    """Each experience's price lists: {experience_id: {kind: {entry_unit: price}}}."""
    out: dict = {}
    for r in db.query(
        """select pl.experience_id, pl.kind, p.entry_unit, p.value
             from spreeblick.price_lists pl
             join spreeblick.prices p on p.price_list_id = pl.id"""):
        (out.setdefault(str(r["experience_id"]), {}).setdefault(r["kind"], {})
            [r["entry_unit"].lower()]) = float(r["value"])
    return out


def _thresholds(caution_level: str, overrides: dict) -> dict:
    """Per adjustable threshold: the standard value, the operator's own, and the value a
    plan uses after caution."""
    stored = performance._all_thresholds()
    used = performance.in_use(caution_level, overrides, stored)
    out: dict = {}
    for code, ranges in THRESHOLD_RANGES.items():
        rule = {}
        for name, (lo, hi) in ranges.items():
            rule[name] = {
                "standard": stored[code][name],
                "yours": ((overrides.get(code) or {}).get("thresholds") or {}).get(name),
                "in_use": round(float(used[code][name]), 4),
                "range": [lo, hi],
                "unit": "days" if "days" in name else "share",
            }
        out[code] = {"thresholds": rule,
                     "min_bookings": {"standard": stored[code].get("min_bookings"),
                                      "in_use": used[code].get("min_bookings")}}
    return out


def _channels(experience_id: str) -> list[dict]:
    return db.query(
        """select c.id as channel_id, c.name, ca.quota_seats, c.commission_pct,
                  c.integration_depth
             from spreeblick.channel_allocations ca
             join spreeblick.channels c on c.id = ca.channel_id
            where ca.experience_id = %(e)s::uuid and ca.date_id is null
            order by c.commission_pct, c.name""",
        {"e": experience_id},
    )


def _seats_by_date(date_ids: list, standing: list[dict]) -> dict[str, list[dict]]:
    """Each appointment's seats per channel: the standing allocation, replaced by the latest
    change written for that appointment."""
    if not date_ids:
        return {}
    channels = {str(c["id"]): c for c in db.query(
        """select id, name, commission_pct, integration_depth from spreeblick.channels""")}
    overlay: dict[str, dict[str, int]] = {}
    for r in db.query(
        """select distinct on (date_id, channel_id) date_id, channel_id, quota_seats
             from spreeblick.channel_allocations
            where date_id = any(%(d)s::uuid[])
            order by date_id, channel_id, created_at desc""", {"d": list(date_ids)}):
        overlay.setdefault(str(r["date_id"]), {})[str(r["channel_id"])] = r["quota_seats"]

    out = {}
    for d in map(str, date_ids):
        seats = {str(c["channel_id"]): c["quota_seats"] for c in standing}
        seats.update(overlay.get(d, {}))
        out[d] = [{"channel_id": cid, "name": channels[cid]["name"], "quota_seats": q,
                   "commission_pct": channels[cid]["commission_pct"],
                   "integration_depth": channels[cid]["integration_depth"],
                   "changed": cid in overlay.get(d, {})}
                  for cid, q in sorted(seats.items(),
                                       key=lambda kv: (float(channels[kv[0]]["commission_pct"]),
                                                       channels[kv[0]]["name"]))]
    return out


def _changes_by_date(experience_id: str, date_ids: list,
                     standing: list[dict]) -> dict[str, list[dict]]:
    """The changes in effect on each appointment: what changed, from what to what, and
    whether a plan or the operator made it."""
    wanted = set(map(str, date_ids))
    kinds = {str(r["id"]): r["kind"] for r in db.query(
        "select id, kind from spreeblick.price_lists where experience_id = %(e)s::uuid",
        {"e": experience_id})}
    names = {str(r["id"]): r["name"] for r in db.query("select id, name from spreeblick.channels")}
    was = {str(c["channel_id"]): c["quota_seats"] for c in standing}
    out: dict[str, list[dict]] = {}
    for r in db.query(
        """select al.id, al.action, al.payload_before, al.payload_after, al.applied_at,
                  al.plan_item_id, p.id as plan_id, p.target_month
             from spreeblick.audit_log al
             left join spreeblick.plan_items pi on pi.id = al.plan_item_id
             left join spreeblick.plans p on p.id = pi.plan_id
            where al.reverted_at is null
              and al.action in ('assign_price_list', 'set_quota', 'move_time')
            order by al.applied_at"""):
        before, after = r["payload_before"] or {}, r["payload_after"] or {}
        common = {"audit_log_id": r["id"], "source": "plan" if r["plan_item_id"] else "you",
                  "plan_id": r["plan_id"], "plan_month": r["target_month"],
                  "applied_at": r["applied_at"]}
        if r["action"] == "assign_price_list":
            for d, to in (after.get("price_list_id") or {}).items():
                if d in wanted:
                    out.setdefault(d, []).append({**common, "what": "price_list",
                        "from": kinds.get((before.get("price_list_id") or {}).get(d)),
                        "to": kinds.get(to)})
        elif r["action"] == "set_quota":
            had = before.get("seats") or was
            seats = [{"channel": names.get(str(a["channel_id"])),
                      "from": had.get(str(a["channel_id"]), 0), "to": a["quota_seats"]}
                     for a in after.get("allocations") or []]
            for d in after.get("date_ids") or []:
                if d in wanted:
                    out.setdefault(d, []).append({**common, "what": "channel_seats",
                                                  "seats": seats})
        elif r["action"] == "move_time" and after.get("date_id") in wanted:
            out.setdefault(after["date_id"], []).append({**common, "what": "start_time",
                "from": before.get("start_at"), "to": after.get("start_at")})
    return out


def _experience_changes(experience_id: str) -> list[dict]:
    """Her edits to the whole experience (details, prices, seats), newest first."""
    return [{"audit_log_id": r["id"], "what": r["action"].removeprefix("edit_"),
             "applied_at": r["applied_at"], "changes": (r["payload_after"] or {}).get("changes")}
            for r in db.query(
                """select id, action, payload_after, applied_at from spreeblick.audit_log
                    where reverted_at is null
                      and action in ('edit_experience', 'edit_prices', 'edit_channel_seats')
                      and payload_after->>'experience_id' = %(e)s
                    order by applied_at desc""", {"e": str(experience_id)})]


@router.get("/experiences/calendar")
def calendar(experience_id: str = Query(...), month: int = Query(...)) -> dict:
    base_year, plan_year = config.YEARS
    db.assert_in_range(base_year, month)
    exp = db.query_one(
        "select id, title from spreeblick.experiences where id = %(e)s::uuid",
        {"e": experience_id},
    )
    if not exp:
        raise HTTPException(404, {"error": "experience_not_found"})

    baseline, planned = _slots(base_year, month, experience_id), _slots(plan_year, month, experience_id)
    diff = comparable_slots.changed_since_baseline(baseline, planned)
    prices_by_kind = prices().get(str(exp["id"]), {})
    channels = _channels(experience_id)

    planned_ids = [r["date_id"] for r in planned]
    seats = _seats_by_date(planned_ids, channels)
    changes = _changes_by_date(experience_id, planned_ids, channels)
    log = changelog.for_dates(experience_id, planned, channels)

    def shape(rows, with_actuals: bool) -> list[dict]:
        out = []
        for r in rows:
            row = {
                "date_id": r["date_id"], "local_date": r["local_date"],
                "weekday": r["weekday"], "slot_time": r["slot_time"],
                "capacity": r["capacity"], "price_list": r["price_list"],
                "adult_price": prices_by_kind.get(r["price_list"], {}).get("adult"),
                "child_price": prices_by_kind.get(r["price_list"], {}).get("child"),
                "channels": channels,
            }
            if with_actuals:
                row |= {"seats_sold": r["seats_sold"], "fill_rate": r["fill_rate"],
                        "net_revenue": r["net_revenue"]}
            else:
                key = (r["weekday"], r["slot_time"])
                d = str(r["date_id"])
                row |= {"gate_status": diff["status_by_slot"].get(key, "matched"),
                        "series_id": r["series_id"],
                        "channels": seats.get(d, channels), "changes": changes.get(d, []),
                        "change_log": log.get(d, [])}
            out.append(row)
        return out

    return {
        "experience_id": exp["id"], "title": exp["title"], "month": month,
        "baseline": shape(baseline, True),
        "planned": shape(planned, False),
        "gate": {"added": diff["added"], "dropped": diff["dropped"]},
        "experience_changes": _experience_changes(exp["id"]),
    }


@router.get("/experiences/settings")
def read_settings(experience_id: str = Query(...)) -> dict:
    e = db.query_one(
        """select id, title, floor_price, max_move_pct, caution,
                  excluded_from_automation, operating_months
             from spreeblick.experiences where id = %(e)s::uuid""",
        {"e": experience_id},
    )
    if not e:
        raise HTTPException(404, {"error": "experience_not_found"})

    s = db.query_one(
        "select season_map, rule_overrides from spreeblick.experience_settings "
        "where experience_id = %(e)s::uuid",
        {"e": experience_id},
    )
    overrides = (s or {}).get("rule_overrides") or {}
    return {
        "experience_id": e["id"], "title": e["title"],
        "limits": {
            "floor_price": float(e["floor_price"]),
            "max_move_pct": float(e["max_move_pct"]),
            "caution": e["caution"],
            "excluded_from_automation": e["excluded_from_automation"],
            "operating_months": e["operating_months"],
        },
        "rules": {
            "season_map": (s or {}).get("season_map") or season.DEFAULT_SEASON_MAP,
            "overrides": overrides,
            "allowed_ranges": THRESHOLD_RANGES,
            "thresholds": _thresholds(e["caution"], overrides),
            "caution_effect": {
                "factor": caution.K[e["caution"]],
                "min_bookings_factor": caution.MIN_BOOKINGS_FACTOR[e["caution"]],
                "price_move_share": caution.MOVE_SHARE[e["caution"]],
            },
        },
    }


class Limits(BaseModel):
    floor_price: float | None = Field(None, gt=0)
    max_move_pct: float | None = Field(None, ge=0, le=100)
    caution: str | None = None
    excluded_from_automation: bool | None = None


class SettingsWrite(BaseModel):
    experience_id: str
    limits: Limits | None = None
    season_map: dict[str, str] | None = None
    rule_overrides: dict | None = None


def _validate_overrides(overrides: dict) -> None:
    for code, body in overrides.items():
        if code not in THRESHOLD_RANGES:
            raise HTTPException(400, {"error": "unknown_rule", "rule": code})
        for name, value in (body or {}).get("thresholds", {}).items():
            bounds = THRESHOLD_RANGES[code].get(name)
            if bounds is None:
                raise HTTPException(400, {
                    "error": "threshold_not_adjustable", "rule": code, "threshold": name})
            lo, hi = bounds
            if not lo <= float(value) <= hi:
                raise HTTPException(400, {
                    "error": "threshold_out_of_range", "rule": code, "threshold": name,
                    "given": value, "allowed": [lo, hi]})


@router.post("/experiences/settings")
def write_settings(body: SettingsWrite) -> dict:
    if body.limits and body.limits.caution and body.limits.caution not in caution.K:
        raise HTTPException(400, {"error": "bad_caution", "allowed": sorted(caution.K)})
    if body.season_map:
        if set(body.season_map) - BANDS:
            raise HTTPException(400, {"error": "bad_season_band", "allowed": sorted(BANDS)})
        if set(body.season_map.values()) - PRICE_KINDS:
            raise HTTPException(400, {"error": "bad_price_kind", "allowed": sorted(PRICE_KINDS)})
    if body.rule_overrides:
        _validate_overrides(body.rule_overrides)

    before = read_settings(body.experience_id)

    with db.transaction() as write:
        if body.limits:
            sets, params = [], {"e": body.experience_id}
            for field in ("floor_price", "max_move_pct", "caution", "excluded_from_automation"):
                value = getattr(body.limits, field)
                if value is not None:
                    sets.append(f"{field} = %({field})s")
                    params[field] = value
            if sets:
                write(f"update spreeblick.experiences set {', '.join(sets)} "
                      f"where id = %(e)s::uuid", params)

        if body.season_map is not None or body.rule_overrides is not None:
            write(
                """insert into spreeblick.experience_settings
                     (experience_id, season_map, rule_overrides)
                   values (%(e)s::uuid,
                           coalesce(%(sm)s::jsonb, %(dsm)s::jsonb),
                           coalesce(%(ro)s::jsonb, '{}'::jsonb))
                   on conflict (experience_id) do update set
                     season_map = coalesce(%(sm)s::jsonb, experience_settings.season_map),
                     rule_overrides = coalesce(%(ro)s::jsonb, experience_settings.rule_overrides),
                     updated_at = now()""",
                {"e": body.experience_id,
                 "sm": None if body.season_map is None else db.json_dumps(body.season_map),
                 "dsm": db.json_dumps(season.DEFAULT_SEASON_MAP),
                 "ro": None if body.rule_overrides is None else db.json_dumps(body.rule_overrides)},
            )

        # Audit the change.
        write(
            """insert into spreeblick.audit_log
                 (actor, action, payload_before, payload_after)
               values ('operator', 'settings_change', %(b)s::jsonb, %(a)s::jsonb)""",
            {"b": db.json_dumps(before), "a": db.json_dumps(body.model_dump(exclude_none=True))},
        )

    return read_settings(body.experience_id)
