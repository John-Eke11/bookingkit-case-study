"""Appointment series and single appointments in the planned year: add, edit and delete."""
import calendar as cal
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from actions.base import _log
from core import config, db
from rules import season

router = APIRouter(prefix="/api", tags=["schedule"])

DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
DAY_NAMES = dict(zip(DAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday",
                            "Saturday", "Sunday")))
ORDINALS = {1: "first", 2: "second", 3: "third", 4: "fourth", -1: "last"}
REPEATS = ("once", "daily", "weekly", "biweekly", "monthly")
GYG_NOTE = ("GetYourGuide may keep showing deleted appointments, with no availability, "
            "for a while after you delete them.")
NO_HISTORY_NOTE = ("{n} of these appointment times had no appointments last year, so there "
                   "are no bookings to compare them with and your plans won't propose "
                   "changes for them yet.")


class Pattern(BaseModel):
    repeat: str
    weekdays: list[str] = []
    week_of_month: int | None = None
    weekday: str | None = None


def _window() -> tuple[date, date]:
    """The planned months: appointments exist only here."""
    year, months = config.YEARS[1], config.MONTHS
    return date(year, min(months), 1), date(year, max(months), cal.monthrange(year, max(months))[1])


def _bad(field: str, error: str, detail: str | None = None) -> dict:
    return {"field": field, "error": error, **({"detail": detail} if detail else {})}


def _reject(problems: list[dict]) -> None:
    if problems:
        raise HTTPException(400, {"error": "invalid_schedule", "fields": problems})


def to_rrule(p: Pattern) -> str:
    if p.repeat == "once":
        return "FREQ=DAILY;COUNT=1"
    if p.repeat == "daily":
        return "FREQ=DAILY"
    if p.repeat in ("weekly", "biweekly"):
        interval = ";INTERVAL=2" if p.repeat == "biweekly" else ""
        days = ",".join(d for d in DAYS if d in p.weekdays)
        return f"FREQ=WEEKLY{interval};BYDAY={days}"
    return f"FREQ=MONTHLY;BYDAY={p.week_of_month}{p.weekday}"


def from_rrule(rrule: str) -> dict:
    parts = dict(kv.split("=", 1) for kv in rrule.split(";"))
    if parts.get("COUNT") == "1":
        return {"repeat": "once"}
    if parts["FREQ"] == "DAILY":
        return {"repeat": "daily"}
    if parts["FREQ"] == "WEEKLY":
        return {"repeat": "biweekly" if parts.get("INTERVAL") == "2" else "weekly",
                "weekdays": parts.get("BYDAY", "").split(",")}
    byday = parts["BYDAY"]
    return {"repeat": "monthly", "week_of_month": int(byday[:-2]), "weekday": byday[-2:]}


def _pattern_problems(p: Pattern) -> list[dict]:
    if p.repeat not in REPEATS:
        return [_bad("pattern.repeat", "unknown_repeat", f"one of {', '.join(REPEATS)}")]
    if p.repeat in ("weekly", "biweekly") and (
            not p.weekdays or set(p.weekdays) - set(DAYS)):
        return [_bad("pattern.weekdays", "bad_weekdays", "at least one of MO to SU")]
    if p.repeat == "monthly" and (p.weekday not in DAYS or p.week_of_month not in ORDINALS):
        return [_bad("pattern.week_of_month", "bad_monthly",
                     "a weekday (MO to SU) and its week of the month: 1 to 4, or -1 for the last")]
    return []


def describe(pattern: dict, start_time: str, starts_on: str, ends_on: str | None) -> str:
    """'Every Tuesday at 14:00', in the words the calendar uses."""
    r = pattern["repeat"]
    if r == "once":
        return f"Once on {date.fromisoformat(starts_on):%-d %B %Y} at {start_time}"
    if r == "daily":
        text = f"Daily at {start_time}"
    elif r in ("weekly", "biweekly"):
        names = [DAY_NAMES[d] for d in DAYS if d in pattern["weekdays"]]
        days = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
        text = f"{'Every other' if r == 'biweekly' else 'Every'} {days} at {start_time}"
    else:
        text = (f"The {ORDINALS[pattern['week_of_month']]} "
                f"{DAY_NAMES[pattern['weekday']]} of each month at {start_time}")
    return text + (f", until {date.fromisoformat(ends_on):%-d %B %Y}" if ends_on else "")


def _dates(rrule: str, starts_on: date, ends_on: date | None, from_date: date,
           operating: list[int]) -> list[date]:
    """The series' dates in the planned months, from from_date, in operating months."""
    lo, hi = _window()
    lo, hi = max(lo, starts_on, from_date), min(hi, ends_on or hi)
    if lo > hi:
        return []
    rule = rrulestr(rrule, dtstart=datetime.combine(starts_on, time()))
    return [d.date() for d in rule.between(datetime.combine(lo, time()),
                                           datetime.combine(hi, time()), inc=True)
            if d.month in operating]


def _experience(q, experience_id: str) -> dict:
    rows = q("""select id, title, timezone, max_participants, operating_months
                  from spreeblick.experiences where id = %(e)s::uuid""", {"e": experience_id})
    if not rows:
        raise HTTPException(404, {"error": "experience_not_found"})
    return rows[0]


def _series(q, series_id: str) -> dict:
    rows = q("""select s.id, s.experience_id, s.rrule, to_char(s.start_time, 'HH24:MI') as start_time,
                       s.valid_from, s.valid_to
                  from spreeblick.date_series s where s.id = %(s)s::uuid""", {"s": series_id})
    if not rows:
        raise HTTPException(404, {"error": "series_not_found"})
    return rows[0]


def _sells_on_gyg(q, experience_id: str) -> bool:
    return bool(q("""select 1 from spreeblick.channel_allocations ca
                       join spreeblick.channels c on c.id = ca.channel_id
                      where ca.experience_id = %(e)s::uuid and ca.date_id is null
                        and c.name = 'GetYourGuide'""", {"e": experience_id}))


def _starts(exp: dict, days: list[date], start_time: str) -> list[datetime]:
    tz = ZoneInfo(exp["timezone"])
    t = time.fromisoformat(start_time)
    return [datetime.combine(d, t, tzinfo=tz) for d in days]


def _no_history(q, exp: dict, starts: list[datetime]) -> int:
    """How many of these weekday-and-time slots had no appointment last year."""
    if not starts:
        return 0
    last_year = {(r["weekday"], r["slot_time"]) for r in q(
        """select distinct weekday, slot_time from spreeblick.history
            where experience_id = %(e)s::uuid and extract(year from local_date) = %(y)s""",
        {"e": exp["id"], "y": config.YEARS[0]})}
    slots = {(s.strftime("%a"), s.strftime("%H:%M")) for s in starts}
    return len(slots - last_year)


def _fill(write, exp: dict, series_id: str, starts: list[datetime],
          replaces: str | None = None) -> dict:
    """Create the series' appointments; one already at that time joins the series instead."""
    if not starts:
        return {"created": 0, "taken_over": 0}
    lists = {}
    for month in {s.month for s in starts}:
        kind = (season.baseline_for(str(exp["id"]), month) or {}).get("target_kind", "standard")
        lists[month] = write("""select id from spreeblick.price_lists
                                 where experience_id = %(e)s::uuid and kind = %(k)s""",
                             {"e": exp["id"], "k": kind})[0]["id"]
    taken = write("""select count(*)::int as n from spreeblick.dates
                      where experience_id = %(e)s::uuid and start_at = any(%(s)s::timestamptz[])
                        and series_id is distinct from %(sid)s::uuid
                        and series_id is distinct from %(old)s::uuid""",
                  {"e": exp["id"], "s": starts, "sid": series_id, "old": replaces})[0]["n"]
    rows = write(
        """insert into spreeblick.dates (experience_id, series_id, start_at, capacity, price_list_id)
           select %(e)s::uuid, %(sid)s::uuid, w.s, %(cap)s, w.pl
             from unnest(%(s)s::timestamptz[], %(pl)s::uuid[]) as w(s, pl)
           on conflict (experience_id, start_at)
           do update set series_id = excluded.series_id, status = 'active'
           returning (xmax = 0) as created""",
        {"e": exp["id"], "sid": series_id, "cap": exp["max_participants"], "s": starts,
         "pl": [lists[s.month] for s in starts]})
    return {"created": sum(r["created"] for r in rows), "taken_over": taken}


def _clear(write, exp: dict, series_id: str, from_date: date,
           keep: list[datetime]) -> dict:
    """Delete the series' unbooked appointments from a date; booked ones stay."""
    params = {"s": series_id, "f": from_date, "tz": exp["timezone"], "y": config.YEARS[1],
              "keep": keep}
    scope = """d.series_id = %(s)s::uuid
               and (d.start_at at time zone %(tz)s)::date >= %(f)s
               and extract(year from d.start_at at time zone %(tz)s) = %(y)s
               and not (d.start_at = any(%(keep)s::timestamptz[]))"""
    booked = write(f"""select count(*)::int as n from spreeblick.dates d where {scope}
                         and exists (select 1 from spreeblick.bookings b where b.date_id = d.id)""",
                   params)[0]["n"]
    removed = write(f"""delete from spreeblick.dates d where {scope}
                          and not exists (select 1 from spreeblick.bookings b
                                           where b.date_id = d.id)
                        returning d.id""", params)
    return {"removed": len(removed), "kept_booked": booked}


def _shape(q, s: dict, exp: dict) -> dict:
    counts = q("""select count(*)::int as n,
                         count(*) filter (where exists (select 1 from spreeblick.bookings b
                                                         where b.date_id = d.id))::int as booked
                    from spreeblick.dates d
                   where d.series_id = %(s)s::uuid
                     and extract(year from d.start_at at time zone %(tz)s) = %(y)s""",
               {"s": s["id"], "tz": exp["timezone"], "y": config.YEARS[1]})[0]
    pattern = from_rrule(s["rrule"])
    lo, _ = _window()
    return {"series_id": s["id"], "pattern": pattern, "start_time": s["start_time"],
            "starts_on": s["valid_from"], "ends_on": s["valid_to"],
            "description": describe(pattern, s["start_time"], s["valid_from"], s["valid_to"]),
            "appointments": counts["n"], "booked": counts["booked"],
            "editable": s["valid_to"] is None or s["valid_to"] >= lo.isoformat()}


@router.get("/experiences/series")
def list_series(experience_id: str = Query(...)) -> dict:
    exp = _experience(db.query, experience_id)
    rows = db.query("""select id, experience_id, rrule, to_char(start_time, 'HH24:MI') as start_time,
                              valid_from, valid_to
                         from spreeblick.date_series where experience_id = %(e)s::uuid
                        order by start_time, valid_from""", {"e": experience_id})
    lo, hi = _window()
    return {"experience_id": exp["id"], "window": {"from": lo, "to": hi},
            "series": [_shape(db.query, s, exp) for s in rows]}


class SeriesNew(BaseModel):
    experience_id: str
    pattern: Pattern
    start_time: str
    starts_on: date
    ends_on: date | None = None


class SeriesEdit(BaseModel):
    from_date: date
    pattern: Pattern | None = None
    start_time: str | None = None
    ends_on: date | None = None


def _time_problems(value: str | None) -> list[dict]:
    try:
        time.fromisoformat(value or "")
        return [] if len(value) == 5 else [_bad("start_time", "bad_time", "HH:MM, such as 14:00")]
    except ValueError:
        return [_bad("start_time", "bad_time", "HH:MM, such as 14:00")]


def _date_problems(field: str, value: date) -> list[dict]:
    lo, hi = _window()
    if value.year != config.YEARS[1] or value <= date.today():
        return [_bad(field, "outside_planned_year",
                     f"a future date in {config.YEARS[1]}; earlier appointments can't be changed")]
    return []


def _in_window_problem(days: list[date]) -> list[dict]:
    if days:
        return []
    lo, hi = _window()
    return [_bad("pattern", "no_appointments",
                 f"this gives no appointments from {lo:%-d %B} to {hi:%-d %B %Y} in the "
                 f"experience's operating months")]


@router.post("/experiences/series")
def add_series(body: SeriesNew) -> dict:
    exp = _experience(db.query, body.experience_id)
    once = body.pattern.repeat == "once"
    ends_on = body.starts_on if once else body.ends_on
    problems = (_pattern_problems(body.pattern) + _time_problems(body.start_time)
                + _date_problems("starts_on", body.starts_on))
    if ends_on and ends_on < body.starts_on:
        problems.append(_bad("ends_on", "before_start", "the end date is before the start date"))
    _reject(problems)
    rrule = to_rrule(body.pattern)
    days = _dates(rrule, body.starts_on, ends_on, body.starts_on, exp["operating_months"])
    _reject(_in_window_problem(days))
    starts = _starts(exp, days, body.start_time)

    with db.transaction() as write:
        sid = write("""insert into spreeblick.date_series
                         (experience_id, rrule, start_time, valid_from, valid_to)
                       values (%(e)s::uuid, %(r)s, %(t)s::time, %(f)s, %(to)s) returning id""",
                    {"e": exp["id"], "r": rrule, "t": body.start_time, "f": body.starts_on,
                     "to": ends_on})[0]["id"]
        counts = _fill(write, exp, sid, starts)
        series = _shape(write, _series(write, sid), exp)
        _log(write, plan_item_id=None, action="add_series", before=None,
             after={"experience_id": exp["id"], "series_id": sid,
                    "description": series["description"], **counts})

    notes = []
    if counts["taken_over"]:
        notes.append(f"{counts['taken_over']} appointments already at these times now belong "
                     f"to this series.")
    unseen = _no_history(db.query, exp, starts)
    if unseen:
        notes.append(NO_HISTORY_NOTE.format(n=unseen if unseen > 1 else "One"))
    return {"series": series, **counts, "notes": notes}


@router.patch("/series/{series_id}")
def edit_series(series_id: str, body: SeriesEdit) -> dict:
    """Change a series from a date on: earlier appointments keep the old pattern."""
    old = _series(db.query, series_id)
    exp = _experience(db.query, old["experience_id"])
    pattern = body.pattern or Pattern(**from_rrule(old["rrule"]))
    start_time = body.start_time or old["start_time"]
    ends_on = body.ends_on if "ends_on" in body.model_fields_set else (
        date.fromisoformat(old["valid_to"]) if old["valid_to"] else None)
    if pattern.repeat == "once":
        ends_on = body.from_date

    problems = (_pattern_problems(pattern) + _time_problems(start_time)
                + _date_problems("from_date", body.from_date))
    if ends_on and ends_on < body.from_date:
        problems.append(_bad("ends_on", "before_start", "the end date is before the change"))
    _reject(problems)

    rrule = to_rrule(pattern)
    starts_on = date.fromisoformat(old["valid_from"])
    split = body.from_date > starts_on
    days = _dates(rrule, body.from_date, ends_on, body.from_date, exp["operating_months"])
    starts = _starts(exp, days, start_time)

    with db.transaction() as write:
        if split:
            write("update spreeblick.date_series set valid_to = %(t)s where id = %(s)s::uuid",
                  {"t": body.from_date - timedelta(days=1), "s": series_id})
            new_id = write("""insert into spreeblick.date_series
                                (experience_id, rrule, start_time, valid_from, valid_to)
                              values (%(e)s::uuid, %(r)s, %(t)s::time, %(f)s, %(to)s)
                              returning id""",
                           {"e": exp["id"], "r": rrule, "t": start_time, "f": body.from_date,
                            "to": ends_on})[0]["id"]
        else:
            new_id = series_id
            write("""update spreeblick.date_series
                        set rrule = %(r)s, start_time = %(t)s::time, valid_from = %(f)s,
                            valid_to = %(to)s
                      where id = %(s)s::uuid""",
                  {"r": rrule, "t": start_time, "f": body.from_date, "to": ends_on,
                   "s": series_id})
        cleared = _clear(write, exp, series_id, body.from_date, starts)
        filled = _fill(write, exp, new_id, starts, replaces=series_id)
        before = describe(from_rrule(old["rrule"]), old["start_time"], old["valid_from"],
                          old["valid_to"])
        series = _shape(write, _series(write, new_id), exp)
        _log(write, plan_item_id=None, action="edit_series",
             before={"series_id": series_id, "description": before},
             after={"experience_id": exp["id"], "series_id": new_id,
                    "from_date": body.from_date, "description": series["description"],
                    **cleared, **filled})

    notes = []
    if cleared["kept_booked"]:
        notes.append(f"{cleared['kept_booked']} booked appointments stay as they were.")
    if cleared["removed"] and _sells_on_gyg(db.query, str(exp["id"])):
        notes.append(GYG_NOTE)
    unseen = _no_history(db.query, exp, starts)
    if unseen:
        notes.append(NO_HISTORY_NOTE.format(n=unseen if unseen > 1 else "One"))
    return {"series": series, **cleared, **filled, "notes": notes}


@router.delete("/series/{series_id}")
def delete_series(series_id: str, from_date: date = Query(...)) -> dict:
    """End a series: its unbooked appointments from the date go; booked ones stay."""
    s = _series(db.query, series_id)
    exp = _experience(db.query, s["experience_id"])
    _reject(_date_problems("from_date", from_date))

    with db.transaction() as write:
        cleared = _clear(write, exp, series_id, from_date, [])
        left = write("select count(*)::int as n from spreeblick.dates where series_id = %(s)s::uuid",
                     {"s": series_id})[0]["n"]
        if left == 0:
            write("delete from spreeblick.date_series where id = %(s)s::uuid", {"s": series_id})
        else:
            write("""update spreeblick.date_series set valid_to = %(t)s
                      where id = %(s)s::uuid and (valid_to is null or valid_to >= %(t)s)""",
                  {"t": from_date - timedelta(days=1), "s": series_id})
        _log(write, plan_item_id=None, action="delete_series",
             before={"series_id": series_id,
                     "description": describe(from_rrule(s["rrule"]), s["start_time"],
                                             s["valid_from"], s["valid_to"])},
             after={"experience_id": exp["id"], "from_date": from_date, **cleared})

    notes = []
    if cleared["kept_booked"]:
        notes.append(f"{cleared['kept_booked']} booked appointments stay as they were.")
    if cleared["removed"] and _sells_on_gyg(db.query, str(exp["id"])):
        notes.append(GYG_NOTE)
    return {**cleared, "notes": notes}


def _appointment(q, date_id: str) -> dict:
    rows = q("""select d.id, d.experience_id, d.start_at, d.capacity, d.price_list_id,
                       d.series_id, pl.kind as price_list, e.timezone,
                       (d.start_at at time zone e.timezone)::date as local_date,
                       exists (select 1 from spreeblick.bookings b where b.date_id = d.id) as booked
                  from spreeblick.dates d
                  join spreeblick.experiences e on e.id = d.experience_id
                  join spreeblick.price_lists pl on pl.id = d.price_list_id
                 where d.id = %(d)s::uuid""", {"d": date_id})
    if not rows:
        raise HTTPException(404, {"error": "appointment_not_found"})
    a = rows[0]
    if _date_problems("date_id", date.fromisoformat(a["local_date"])):
        raise HTTPException(409, {"error": "appointment_not_editable",
                                  "detail": f"only future appointments in {config.YEARS[1]} "
                                            f"can be changed"})
    return a


@router.delete("/appointments/{date_id}")
def delete_appointment(date_id: str) -> dict:
    """Delete one appointment; the rest of its series stays."""
    a = _appointment(db.query, date_id)
    if a["booked"]:
        raise HTTPException(409, {"error": "appointment_has_bookings",
                                  "detail": "an appointment with bookings can't be deleted"})
    with db.transaction() as write:
        write("delete from spreeblick.dates where id = %(d)s::uuid", {"d": date_id})
        _log(write, plan_item_id=None, action="delete_appointment",
             before={k: a[k] for k in ("id", "start_at", "series_id", "price_list")},
             after={"experience_id": a["experience_id"], "date_id": date_id})
    return {"deleted": 1,
            "notes": [GYG_NOTE] if _sells_on_gyg(db.query, a["experience_id"]) else []}


class AppointmentSeats(BaseModel):
    channel_id: str
    quota_seats: int


class AppointmentEdit(BaseModel):
    price_list: str | None = None
    start_time: str | None = None
    channels: list[AppointmentSeats] | None = None


def _effective_seats(q, a: dict) -> dict[str, int]:
    seats = {str(r["channel_id"]): r["quota_seats"] for r in q(
        """select channel_id, quota_seats from spreeblick.channel_allocations
            where experience_id = %(e)s::uuid and date_id is null""", {"e": a["experience_id"]})}
    seats.update({str(r["channel_id"]): r["quota_seats"] for r in q(
        """select distinct on (channel_id) channel_id, quota_seats
             from spreeblick.channel_allocations where date_id = %(d)s::uuid
            order by channel_id, created_at desc""", {"d": a["id"]})})
    return seats


@router.patch("/appointments/{date_id}")
def edit_appointment(date_id: str, body: AppointmentEdit) -> dict:
    """Override one appointment's price list, start time or seats per channel."""
    a = _appointment(db.query, date_id)
    problems = []

    target = None
    if body.price_list is not None and body.price_list != a["price_list"]:
        rows = db.query("""select pl.id, p.value as adult, e.floor_price
                             from spreeblick.price_lists pl
                             join spreeblick.prices p on p.price_list_id = pl.id
                                  and p.entry_unit = 'ADULT'
                             join spreeblick.experiences e on e.id = pl.experience_id
                            where pl.experience_id = %(e)s::uuid and pl.kind = %(k)s""",
                        {"e": a["experience_id"], "k": body.price_list})
        if not rows:
            problems.append(_bad("price_list", "unknown_price_list"))
        elif rows[0]["adult"] < rows[0]["floor_price"]:
            problems.append(_bad("price_list", "below_floor",
                                 "this price list's adult price is below your floor price"))
        else:
            target = rows[0]["id"]

    new_start = None
    if body.start_time is not None:
        problems += _time_problems(body.start_time)
        if not problems:
            new_start = datetime.combine(date.fromisoformat(a["local_date"]),
                                         time.fromisoformat(body.start_time),
                                         tzinfo=ZoneInfo(a["timezone"]))
            if a["booked"]:
                problems.append(_bad("start_time", "has_bookings",
                                     "an appointment with bookings can't be moved"))
            elif db.query("""select 1 from spreeblick.dates where experience_id = %(e)s::uuid
                               and start_at = %(s)s and id <> %(d)s::uuid""",
                          {"e": a["experience_id"], "s": new_start, "d": date_id}):
                problems.append(_bad("start_time", "time_taken",
                                     "there's already an appointment at that time"))

    seats_now = _effective_seats(db.query, a)
    seats_new = None
    if body.channels is not None:
        channels = {str(c["id"]): c for c in db.query(
            "select id, name, active from spreeblick.channels where vendor_id = %(vendor)s::uuid",
            db.VENDOR)}
        seats_new = {}
        for c in body.channels:
            field = f"channels.{c.channel_id}"
            if c.channel_id not in channels:
                problems.append(_bad(field, "unknown_channel"))
            elif c.quota_seats < 0:
                problems.append(_bad(field, "out_of_range", "0 seats or more"))
            elif not channels[c.channel_id]["active"] and not seats_now.get(c.channel_id):
                problems.append(_bad(field, "channel_switched_off",
                                     f"{channels[c.channel_id]['name']} is switched off "
                                     f"in your profile"))
            else:
                seats_new[c.channel_id] = c.quota_seats
        if sum(seats_new.values()) > a["capacity"]:
            problems.append(_bad("channels", "over_capacity",
                                 f"{sum(seats_new.values())} seats for {a['capacity']} places"))
    _reject(problems)

    with db.transaction() as write:
        if target:
            write("update spreeblick.dates set price_list_id = %(p)s::uuid where id = %(d)s::uuid",
                  {"p": target, "d": date_id})
            _log(write, plan_item_id=None, action="assign_price_list",
                 before={"price_list_id": {date_id: a["price_list_id"]}},
                 after={"experience_id": a["experience_id"],
                        "price_list_id": {date_id: target}})
        if new_start and new_start != datetime.fromisoformat(a["start_at"]):
            moved = write("update spreeblick.dates set start_at = %(s)s where id = %(d)s::uuid "
                          "returning start_at", {"s": new_start, "d": date_id})[0]["start_at"]
            _log(write, plan_item_id=None, action="move_time",
                 before={"date_id": date_id, "start_at": a["start_at"]},
                 after={"experience_id": a["experience_id"], "date_id": date_id,
                        "start_at": moved})
        if seats_new is not None:
            changed = {cid: seats_new.get(cid, 0) for cid in set(seats_now) | set(seats_new)
                       if seats_now.get(cid, 0) != seats_new.get(cid, 0)}
            for cid, q in changed.items():
                write("""insert into spreeblick.channel_allocations
                           (experience_id, channel_id, date_id, quota_seats, valid_from, valid_to)
                         values (%(e)s::uuid, %(c)s::uuid, %(d)s::uuid, %(q)s, %(f)s, %(f)s)""",
                      {"e": a["experience_id"], "c": cid, "d": date_id, "q": q,
                       "f": a["local_date"]})
            if changed:
                _log(write, plan_item_id=None, action="set_quota",
                     before={"seats": seats_now},
                     after={"experience_id": a["experience_id"], "date_ids": [date_id],
                            "allocations": [{"channel_id": c, "quota_seats": q}
                                            for c, q in changed.items()]})
        out = _appointment(write, date_id)
    return {"date_id": date_id, "price_list": out["price_list"], "start_at": out["start_at"],
            "channels": _effective_seats(db.query, out)}
