"""Booking-level rows, joined and filterable. lead_time_days is computed, not stored."""
from fastapi import APIRouter, HTTPException, Query

from core import db

router = APIRouter(prefix="/api", tags=["history"])

MAX_PAGE_SIZE = 500
WEEKDAYS = {"Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"}
STATUSES = {"confirmed", "cancelled", "no_show", "completed"}


@router.get("/history")
def history(
    year: int = Query(...),
    month: int = Query(...),
    experience_id: str | None = None,
    channel_id: str | None = None,
    weekday: str | None = None,
    slot_time: str | None = None,
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(100, ge=1, le=MAX_PAGE_SIZE),
) -> dict:
    y, m = db.assert_in_range(year, month)

    # Closed sets, so a typo is a 400 rather than an empty page.
    if weekday and weekday not in WEEKDAYS:
        raise HTTPException(400, {"error": "bad_weekday", "allowed": sorted(WEEKDAYS)})
    if status and status not in STATUSES:
        raise HTTPException(400, {"error": "bad_status", "allowed": sorted(STATUSES)})

    params = {
        "year": y, "month": m,
        "e": experience_id, "c": channel_id, "wd": weekday, "st": slot_time, "s": status,
        "limit": page_size, "offset": (page - 1) * page_size,
    }

    rows = db.query(
        """
        select b.id                                      as booking_id,
               b.created_at,
               h.local_date, h.weekday, h.slot_time,
               h.experience,
               c.name                                    as channel,
               c.commission_pct,
               b.entry_unit, b.quantity, b.unit_price_paid,
               round(b.quantity * b.unit_price_paid, 2)  as gross,
               round(b.quantity * b.unit_price_paid
                     * (1 - c.commission_pct / 100.0), 2) as net,
               b.status,
               (h.local_date - b.created_at::date)::int  as lead_time_days,
               count(*) over ()::int                     as total
          from spreeblick.bookings b
          join spreeblick.history  h on h.date_id = b.date_id
          join spreeblick.channels c on c.id      = b.channel_id
         where extract(year  from h.local_date) = %(year)s
           and extract(month from h.local_date) = %(month)s
           and (%(e)s::uuid is null or h.experience_id = %(e)s::uuid)
           and (%(c)s::uuid is null or b.channel_id    = %(c)s::uuid)
           and (%(wd)s::text is null or h.weekday      = %(wd)s)
           and (%(st)s::text is null or h.slot_time    = %(st)s)
           and (%(s)s::text  is null or b.status       = %(s)s)
         order by b.created_at desc
         limit %(limit)s offset %(offset)s
        """,
        params,
    )

    # The window count is unavailable on an empty page, so count separately there.
    if rows:
        total = rows[0]["total"]
    else:
        total = db.query_one(
            """
            select count(*)::int as total
              from spreeblick.bookings b
              join spreeblick.history  h on h.date_id = b.date_id
             where extract(year  from h.local_date) = %(year)s
               and extract(month from h.local_date) = %(month)s
               and (%(e)s::uuid is null or h.experience_id = %(e)s::uuid)
               and (%(c)s::uuid is null or b.channel_id    = %(c)s::uuid)
               and (%(wd)s::text is null or h.weekday      = %(wd)s)
               and (%(st)s::text is null or h.slot_time    = %(st)s)
               and (%(s)s::text  is null or b.status       = %(s)s)
            """,
            params,
        )["total"]

    for r in rows:
        r.pop("total", None)

    return {"total": total, "page": page, "page_size": page_size, "rows": rows}
