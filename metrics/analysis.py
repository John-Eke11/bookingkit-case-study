"""The analyze bundle (§4.2): metrics grouped and filtered on request. Pure SQL.

Not mounted on any endpoint; the grounder eval was built against its output.
"""
from __future__ import annotations

from typing import Literal

from core import db
from metrics.sales import ACTIVE, DEPARTURE_CTES, base_params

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

    params = base_params(f["year"], f["month"], None, f["channel_ids"])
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
        with {DEPARTURE_CTES},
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
           where b.channel_id = any(%(channel_ids)s::uuid[]) and {ACTIVE}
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
