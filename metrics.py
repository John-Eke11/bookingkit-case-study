"""Metric computation for the rules engine and the analyze bundle. Pure SQL, no models."""
from __future__ import annotations

from typing import Any, Literal

import db

# Two peer means, deliberately named apart:
#   peer_mean_fill_rate_within_experience -- other slots of the same experience (rules)
#   peer_mean_fill_rate                   -- other groups of the bundle (analyze)

# Seats, revenue and sellout exclude cancelled/no-show; n_bookings and cancellation_rate
# count every status.
_ACTIVE = "b.status not in ('cancelled','no_show')"

# A slot is a (weekday, slot_time) pair within one experience, not a dates row.
_DEPARTURE_CTES = f"""
    dep as (
      select h.*, e.max_participants as cap
        from spreeblick.history h
        join spreeblick.experiences e on e.id = h.experience_id
       where extract(year  from h.local_date) = %(year)s
         and extract(month from h.local_date) = %(month)s
         and (%(experience_id)s::uuid is null or h.experience_id = %(experience_id)s::uuid)
    ),
    -- from bookings, not the view: the view is channel-agnostic so a channel filter
    -- could not reach it
    bk as (
      select d.date_id,
             sum(b.quantity)::int                                        as seats_sold,
             round(sum(b.quantity * b.unit_price_paid), 2)               as gross_revenue,
             round(sum(b.quantity * b.unit_price_paid
                       * (1 - c.commission_pct / 100.0)), 2)             as net_revenue,
             round(sum(case when c.commission_pct > 0
                            then b.quantity * b.unit_price_paid
                                 * (1 - c.commission_pct / 100.0)
                            else 0 end), 2)                              as net_commissioned
        from dep d
        join spreeblick.bookings b on b.date_id = d.date_id
        join spreeblick.channels c on c.id = b.channel_id
       where {_ACTIVE}
         and (%(channel_ids)s::uuid[] is null or b.channel_id = any(%(channel_ids)s::uuid[]))
       group by d.date_id
    ),
    -- cumulative active seats, for days_to_sellout
    cum as (
      select d.date_id, d.cap, d.local_date, b.created_at,
             sum(b.quantity) over (
               partition by d.date_id order by b.created_at
               rows between unbounded preceding and current row
             ) as running
        from dep d
        join spreeblick.bookings b on b.date_id = d.date_id
       where {_ACTIVE}
         and (%(channel_ids)s::uuid[] is null or b.channel_id = any(%(channel_ids)s::uuid[]))
    ),
    sellout as (
      select date_id,
             min(extract(epoch from (local_date::timestamptz - created_at)) / 86400.0)
               filter (where running >= cap * 0.95) as dts
        from cum group by date_id
    ),
    chan as (
      select d.date_id,
             count(*)::int as n_bookings,
             avg(extract(epoch from (d.local_date::timestamptz - b.created_at)) / 86400.0) as mean_lead,
             count(*) filter (where b.status in ('cancelled','no_show'))::numeric
               / nullif(count(*), 0) as cancel_rate
        from dep d
        join spreeblick.bookings b on b.date_id = d.date_id
       where (%(channel_ids)s::uuid[] is null or b.channel_id = any(%(channel_ids)s::uuid[]))
       group by d.date_id
    )
"""


def _base_params(year: int, month: int, experience_id: str | None = None,
                 channel_ids: list[str] | None = None) -> dict:
    return {"year": year, "month": month,
            "experience_id": experience_id,
            "channel_ids": channel_ids or None}


# ---------------------------------------------------------------------------
# Slot metrics -- what quiet / underpriced / dependent read
# ---------------------------------------------------------------------------

def slot_metrics(year: int, month: int, experience_id: str | None = None) -> list[dict]:
    """One row per (experience, weekday, slot_time). All four rules evaluate at this grain."""
    db.assert_in_range(year, month)
    return db.query(
        f"""
        with {_DEPARTURE_CTES},
        slot as (
          select d.experience_id, d.experience, d.weekday, d.slot_time,
                 count(*)::int                                   as departures,
                 sum(d.capacity)::int                            as capacity_seats,
                 coalesce(sum(bk.seats_sold), 0)::int            as seats_sold,
                 round(coalesce(sum(bk.seats_sold), 0)::numeric
                       / nullif(sum(d.capacity), 0), 4)          as fill_rate,
                 round(coalesce(sum(bk.gross_revenue), 0), 2)    as gross_revenue,
                 round(coalesce(sum(bk.net_revenue), 0), 2)      as net_revenue,
                 round(coalesce(sum(bk.net_revenue), 0)
                       / nullif(sum(d.capacity), 0), 4)          as revpas,
                 round(sum(bk.net_commissioned)
                       / nullif(sum(bk.net_revenue), 0), 4)      as commissioned_share,
                 round(avg(ch.mean_lead)::numeric, 2)            as mean_lead_time_days,
                 round(avg(ch.cancel_rate)::numeric, 4)          as cancellation_rate,
                 round(avg(so.dts)::numeric, 2)                  as days_to_sellout,
                 coalesce(sum(ch.n_bookings), 0)::int            as n_bookings
            from dep d
            left join bk on bk.date_id = d.date_id
            left join chan ch on ch.date_id = d.date_id
            left join sellout so on so.date_id = d.date_id
           group by d.experience_id, d.experience, d.weekday, d.slot_time
        )
        select s.*,
               -- self-excluded peer mean; null when an experience has one slot
               case when count(*) over (partition by s.experience_id) > 1
                    then round((
                           (avg(s.fill_rate) over (partition by s.experience_id)
                            * count(*) over (partition by s.experience_id)) - s.fill_rate
                         )::numeric / (count(*) over (partition by s.experience_id) - 1), 4)
               end as peer_mean_fill_rate_within_experience
          from slot s
         order by s.experience, s.weekday, s.slot_time
        """,
        _base_params(year, month, experience_id),
    )


def slot_date_ids(year: int, month: int, experience_id: str,
                  weekday: str, slot_time: str) -> list[str]:
    """The date_ids a slot-level action expands to."""
    db.assert_in_range(year, month)
    rows = db.query(
        """
        select date_id from spreeblick.history
         where experience_id = %(e)s::uuid
           and extract(year  from local_date) = %(year)s
           and extract(month from local_date) = %(month)s
           and weekday = %(wd)s and slot_time = %(st)s
         order by local_date
        """,
        {"e": experience_id, "year": year, "month": month, "wd": weekday, "st": slot_time},
    )
    return [r["date_id"] for r in rows]


# ---------------------------------------------------------------------------
# Experience metrics -- what unexposed reads, and what the dashboard reports
# ---------------------------------------------------------------------------

def experience_metrics(year: int, month: int, experience_id: str | None = None) -> list[dict]:
    """One row per experience, with its standing channel allocation."""
    db.assert_in_range(year, month)
    base = db.query(
        f"""
        with {_DEPARTURE_CTES}
        select d.experience_id, d.experience,
               count(*)::int                                as departures,
               sum(d.capacity)::int                         as capacity_seats,
               coalesce(sum(bk.seats_sold), 0)::int         as seats_sold,
               round(coalesce(sum(bk.seats_sold), 0)::numeric
                     / nullif(sum(d.capacity), 0), 4)       as fill_rate,
               round(coalesce(sum(bk.gross_revenue), 0), 2) as gross_revenue,
               round(coalesce(sum(bk.net_revenue), 0), 2)   as net_revenue,
               round(coalesce(sum(bk.net_revenue), 0)
                     / nullif(sum(d.capacity), 0), 4)       as revpas,
               round(sum(bk.net_commissioned)
                     / nullif(sum(bk.net_revenue), 0), 4)   as commissioned_share,
               coalesce(sum(ch.n_bookings), 0)::int         as n_bookings
          from dep d
          left join bk on bk.date_id = d.date_id
          left join chan ch on ch.date_id = d.date_id
         group by d.experience_id, d.experience
         order by d.experience
        """,
        _base_params(year, month, experience_id),
    )

    alloc = db.query(
        """
        select ca.experience_id, ca.channel_id, c.name, ca.quota_seats::int,
               c.commission_pct, c.integration_depth
          from spreeblick.channel_allocations ca
          join spreeblick.channels c on c.id = ca.channel_id
         where ca.date_id is null
           and (%(e)s::uuid is null or ca.experience_id = %(e)s::uuid)
         order by c.commission_pct, c.name
        """,
        {"e": experience_id},
    )
    caps = {r["id"]: r["max_participants"]
            for r in db.query("select id, max_participants::int from spreeblick.experiences")}

    for e in base:
        channels = [
            {k: a[k] for k in
             ("channel_id", "name", "quota_seats", "commission_pct", "integration_depth")}
            for a in alloc if a["experience_id"] == e["experience_id"]
        ]
        allocated = sum(c["quota_seats"] for c in channels)
        e["channels"] = channels
        e["channel_count"] = len(channels)
        e["allocated_seats"] = allocated
        e["free_seats"] = caps.get(e["experience_id"], 0) - allocated
    return base


# ---------------------------------------------------------------------------
# The analyze bundle (§4.2)
# ---------------------------------------------------------------------------

GroupBy = Literal["experience", "slot", "channel", "weekday"]

# Fixed expressions: no column name or fragment ever comes from the caller.
_GROUP_EXPR: dict[str, dict[str, str]] = {
    "experience": {"key": "d.experience_id::text", "label": "d.experience"},
    "slot":       {"key": "d.weekday || ' ' || d.slot_time",
                   "label": "d.weekday || ' ' || d.slot_time"},
    "weekday":    {"key": "d.weekday", "label": "d.weekday"},
    "channel":    {"key": "bkc.channel_id::text", "label": "bkc.channel_name"},
}

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def resolve_filters(raw: dict) -> dict:
    """Expand omitted dimensions to the full list and sort, so equivalent filters hash alike."""
    year, month = db.assert_in_range(raw.get("year"), raw.get("month"))
    group_by = raw.get("group_by")
    if group_by not in _GROUP_EXPR:
        raise ValueError(f"group_by must be one of {sorted(_GROUP_EXPR)}, got {group_by!r}")

    all_experiences = [r["id"] for r in
                       db.query("select id from spreeblick.experiences order by id")]
    all_channels = [r["id"] for r in
                    db.query("select id from spreeblick.channels order by id")]
    all_slot_times = [r["slot_time"] for r in db.query(
        """select distinct slot_time from spreeblick.history
            where extract(year from local_date) = %(y)s
              and extract(month from local_date) = %(m)s
            order by slot_time""", {"y": year, "m": month})]

    def pick(given, default):
        return sorted(given) if given else sorted(default)

    return {
        "year": year, "month": month, "group_by": group_by,
        "experience_ids": pick(raw.get("experience_ids"), all_experiences),
        "channel_ids": pick(raw.get("channel_ids"), all_channels),
        "weekdays": pick(raw.get("weekdays"), WEEKDAYS),
        "slot_times": pick(raw.get("slot_times"), all_slot_times),
    }


def analyze_bundle(f: dict) -> dict:
    """The metric bundle: every figure an insight may state.

    Under group_by='channel' seats and money are attributed per channel, and the
    capacity-derived fields (capacity_seats, fill_rate, revpas) are null -- a departure's
    capacity is shared across channels, so a per-channel fill rate is not defined.
    """
    db.assert_in_range(f["year"], f["month"])
    expr = _GROUP_EXPR[f["group_by"]]
    by_channel = f["group_by"] == "channel"

    total_channels = db.query_one("select count(*)::int as n from spreeblick.channels")["n"]
    channel_scope = "all" if len(f["channel_ids"]) >= total_channels else "subset"

    params = _base_params(f["year"], f["month"], None, f["channel_ids"])
    params.update({"experience_ids": f["experience_ids"],
                   "weekdays": f["weekdays"],
                   "slot_times": f["slot_times"]})

    if by_channel:
        src = "bkc"
        join = "join bk_chan bkc on bkc.date_id = d.date_id"
        cap_expr = "null::int"
        fill_expr = "null::numeric"
        revpas_expr = "null::numeric"
        nbk_expr = "coalesce(sum(bkc.n_bookings), 0)::int"
    else:
        src = "bk"
        join = "left join bk on bk.date_id = d.date_id"
        cap_expr = "sum(d.capacity)::int"
        fill_expr = ("round(coalesce(sum(bk.seats_sold), 0)::numeric "
                     "/ nullif(sum(d.capacity), 0), 4)")
        revpas_expr = ("round(coalesce(sum(bk.net_revenue), 0) "
                       "/ nullif(sum(d.capacity), 0), 4)")
        nbk_expr = "coalesce(sum(ch.n_bookings), 0)::int"

    groups = db.query(
        f"""
        with {_DEPARTURE_CTES},
        filtered as (
          select d.* from dep d
           where d.experience_id = any(%(experience_ids)s::uuid[])
             and d.weekday       = any(%(weekdays)s::text[])
             and d.slot_time     = any(%(slot_times)s::text[])
        ),
        -- per (date, channel): the history view has no channel dimension
        bk_chan as (
          select d.date_id, b.channel_id, c.name as channel_name,
                 sum(b.quantity)::int                            as seats_sold,
                 round(sum(b.quantity * b.unit_price_paid), 2)   as gross_revenue,
                 round(sum(b.quantity * b.unit_price_paid
                           * (1 - c.commission_pct / 100.0)), 2) as net_revenue,
                 round(sum(case when c.commission_pct > 0
                                then b.quantity * b.unit_price_paid
                                     * (1 - c.commission_pct / 100.0)
                                else 0 end), 2)                  as net_commissioned,
                 count(*)::int                                   as n_bookings
            from filtered d
            join spreeblick.bookings b on b.date_id = d.date_id
            join spreeblick.channels c on c.id = b.channel_id
           where b.channel_id = any(%(channel_ids)s::uuid[]) and {_ACTIVE}
           group by d.date_id, b.channel_id, c.name
        ),
        grouped as (
          select {expr['key']} as group_key,
                 {expr['label']} as group_label,
                 count(distinct d.date_id)::int           as departures,
                 {cap_expr}                               as capacity_seats,
                 coalesce(sum({src}.seats_sold), 0)::int  as seats_sold,
                 {fill_expr}                              as fill_rate,
                 round(coalesce(sum({src}.gross_revenue), 0), 2) as gross_revenue,
                 round(coalesce(sum({src}.net_revenue), 0), 2)   as net_revenue,
                 {revpas_expr}                            as revpas,
                 round(sum({src}.net_commissioned)
                       / nullif(sum({src}.net_revenue), 0), 4)   as commissioned_share,
                 round(avg(ch.mean_lead)::numeric, 2)     as mean_lead_time_days,
                 round(avg(ch.cancel_rate)::numeric, 4)   as cancellation_rate,
                 round(avg(so.dts)::numeric, 2)           as days_to_sellout,
                 {nbk_expr}                               as n_bookings
            from filtered d
            {join}
            left join chan ch on ch.date_id = d.date_id
            left join sellout so on so.date_id = d.date_id
           group by 1, 2
        )
        select g.*,
               -- self-excluded mean across the other groups in this bundle
               case when count(*) over () > 1 and g.fill_rate is not null
                    then round((
                           (avg(g.fill_rate) over () * count(*) over ()) - g.fill_rate
                         )::numeric / (count(*) over () - 1), 4)
               end as peer_mean_fill_rate
          from grouped g
         order by g.group_label
        """,
        params,
    )

    cap = sum(g["capacity_seats"] or 0 for g in groups)
    seats = sum(g["seats_sold"] or 0 for g in groups)
    net = round(sum(float(g["net_revenue"] or 0) for g in groups), 2)
    return {
        "filters": f,
        # 'subset' means fill covers only the selected channels.
        "channel_scope": channel_scope,
        "capacity_defined": not by_channel,
        "groups": groups,
        "total": {
            "departures": sum(g["departures"] or 0 for g in groups),
            "capacity_seats": cap if not by_channel else None,
            "seats_sold": seats,
            "net_revenue": net,
            "n_bookings": sum(g["n_bookings"] or 0 for g in groups),
            "fill_rate": round(seats / cap, 4) if (cap and not by_channel) else None,
            "revpas": round(net / cap, 4) if (cap and not by_channel) else None,
        },
    }
