"""Sales figures per slot and per experience, for the rules and the dashboard. Pure SQL."""
from __future__ import annotations

from core import db

# Two peer means, deliberately named apart:
#   peer_mean_fill_rate_within_experience -- other slots of the same experience (rules)
#   peer_mean_fill_rate                   -- other groups of the bundle (analyze)

# Seats, revenue and sellout exclude cancelled/no-show; n_bookings and cancellation_rate
# count every status.
ACTIVE = "b.status not in ('cancelled','no_show')"

# A slot is a (weekday, slot_time) pair within one experience, not a dates row.
DEPARTURE_CTES = f"""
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
       where {ACTIVE}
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
       where {ACTIVE}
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


def base_params(year: int, month: int, experience_id: str | None = None,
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
        with {DEPARTURE_CTES},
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
        base_params(year, month, experience_id),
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
        with {DEPARTURE_CTES}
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
        base_params(year, month, experience_id),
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
