"""The business profile: details, channels switched on or off, and account-wide season bands."""
import re

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from core import db

router = APIRouter(prefix="/api", tags=["profile"])

VENDOR_FIELDS = ("name", "owner_name", "legal_company_name", "url", "service_email",
                 "service_phone", "city", "country")
READ_ONLY = {
    "currency": "every price and figure on the account is in this currency",
    "timezone": "departures and dates on the account are read in this time zone",
    "activation_date": "the date the account started selling is a fact, not a setting",
}
BANDS = {"low", "mid", "high"}
MONTHS = [str(m) for m in range(1, 13)]

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_URL = re.compile(r"^https?://[^\s/$.?#][^\s]*\.[^\s]+$", re.IGNORECASE)
_COUNTRY = re.compile(r"^[A-Z]{2}$")


def _covers(month: int, lo: int, hi: int) -> bool:
    return lo <= month <= hi if lo <= hi else (month >= lo or month <= hi)


def _seasons(rows: list[dict]) -> dict[str, str | None]:
    """Account-wide bands as month -> band."""
    return {m: next((r["band"] for r in rows if _covers(int(m), r["month_from"], r["month_to"])),
                    None) for m in MONTHS}


def _ranges(bands: dict[str, str]) -> list[tuple[str, int, int]]:
    """Month -> band as (band, from, to) runs, joining a run across the year end."""
    runs: list[list] = []
    for m in range(1, 13):
        band = bands[str(m)]
        if runs and runs[-1][0] == band:
            runs[-1][2] = m
        else:
            runs.append([band, m, m])
    if len(runs) > 1 and runs[0][0] == runs[-1][0]:
        last = runs.pop()
        runs[0][1] = last[1]
    return [tuple(r) for r in runs]


def _read(q) -> dict:
    vendor = q(
        f"""select {', '.join(VENDOR_FIELDS)}, currency, timezone, activation_date
              from spreeblick.vendors where id = %(vendor)s::uuid""", db.VENDOR)[0]
    channels = q(
        """select c.id, c.name, c.kind, c.commission_pct, c.integration_depth, c.active,
                  (select count(distinct ca.experience_id) from spreeblick.channel_allocations ca
                    where ca.channel_id = c.id and ca.date_id is null)::int
                    as experiences_allocated
             from spreeblick.channels c
            where c.vendor_id = %(vendor)s::uuid
            order by c.commission_pct, c.name""", db.VENDOR)
    seasons = q(
        """select band, month_from, month_to from spreeblick.seasons
            where vendor_id = %(vendor)s::uuid and experience_id is null""", db.VENDOR)
    return {"vendor": vendor,
            "channels": [{**c, "commission_pct": float(c["commission_pct"])} for c in channels],
            "seasons": _seasons(seasons)}


@router.get("/profile")
def read_profile() -> dict:
    return _read(db.query)


class ChannelSwitch(BaseModel):
    id: str
    active: bool


class ProfileEdit(BaseModel):
    vendor: dict | None = None
    channels: list[ChannelSwitch] | None = None
    seasons: dict[str, str] | None = None


def _vendor_problems(vendor: dict) -> tuple[dict, list[dict]]:
    """The cleaned vendor fields, and every field that fails."""
    clean, problems = {}, []
    for field, value in vendor.items():
        if field in READ_ONLY:
            problems.append({"field": f"vendor.{field}", "error": "read_only_field",
                             "detail": f"set when the account was created: {READ_ONLY[field]}"})
            continue
        if field not in VENDOR_FIELDS:
            problems.append({"field": f"vendor.{field}", "error": "unknown_field"})
            continue
        if value is not None and not isinstance(value, str):
            problems.append({"field": f"vendor.{field}", "error": "not_text"})
            continue
        text = (value or "").strip() or None
        if field == "country" and text:
            text = text.upper()
        if field == "name" and not (text and len(text) <= 80):
            problems.append({"field": "vendor.name", "error": "bad_length",
                             "detail": "the trading name is required, 1 to 80 characters"})
        elif field == "owner_name" and text and len(text) > 80:
            problems.append({"field": "vendor.owner_name", "error": "bad_length",
                             "detail": "at most 80 characters"})
        elif text and len(text) > 200:
            problems.append({"field": f"vendor.{field}", "error": "bad_length",
                             "detail": "at most 200 characters"})
        elif field == "service_email" and text and not _EMAIL.match(text):
            problems.append({"field": "vendor.service_email", "error": "bad_email"})
        elif field == "url" and text and not _URL.match(text):
            problems.append({"field": "vendor.url", "error": "bad_url",
                             "detail": "a web address starting with http:// or https://"})
        elif field == "country" and text and not _COUNTRY.match(text):
            problems.append({"field": "vendor.country", "error": "bad_country",
                             "detail": "a two-letter country code, such as DE"})
        clean[field] = text
    return clean, problems


@router.patch("/profile")
def edit_profile(body: ProfileEdit) -> dict:
    """All-or-nothing: every field is checked before anything is written."""
    problems: list[dict] = []
    vendor: dict = {}
    if body.vendor:
        vendor, problems = _vendor_problems(body.vendor)

    known = {str(c["id"]) for c in db.query(
        "select id from spreeblick.channels where vendor_id = %(vendor)s::uuid", db.VENDOR)}
    for c in body.channels or []:
        if c.id not in known:
            problems.append({"field": f"channels.{c.id}", "error": "unknown_channel"})

    if body.seasons is not None:
        if sorted(body.seasons, key=lambda k: int(k) if k.isdigit() else 99) != MONTHS:
            problems.append({"field": "seasons", "error": "twelve_months_required",
                             "detail": "send a band for each month, 1 to 12"})
        bad = sorted(m for m, b in body.seasons.items() if b not in BANDS)
        if bad:
            problems.append({"field": "seasons", "error": "bad_band",
                             "detail": f"months {', '.join(bad)} need low, mid or high"})

    if problems:
        raise HTTPException(400, {"error": "invalid_profile", "fields": problems})

    with db.transaction() as write:
        before = _read(write)

        def audit(group: str, after) -> None:
            write("""insert into spreeblick.audit_log
                       (actor, action, payload_before, payload_after)
                     values ('operator', 'settings_change', %(b)s::jsonb, %(a)s::jsonb)""",
                  {"b": db.json_dumps({group: before[group]}),
                   "a": db.json_dumps({group: after})})

        changed = {k: v for k, v in vendor.items() if before["vendor"].get(k) != v}
        if changed:
            sets = ", ".join(f"{k} = %({k})s" for k in changed)
            write(f"update spreeblick.vendors set {sets} where id = %(vendor)s::uuid",
                  {**changed, **db.VENDOR})
            audit("vendor", changed)

        active = {str(c["id"]): c["active"] for c in before["channels"]}
        switched = [c for c in body.channels or [] if active[c.id] != c.active]
        if switched:
            for c in switched:
                write("update spreeblick.channels set active = %(a)s where id = %(i)s::uuid",
                      {"a": c.active, "i": c.id})
            audit("channels", [c.model_dump() for c in switched])

        if body.seasons is not None and body.seasons != before["seasons"]:
            write("""delete from spreeblick.seasons
                      where vendor_id = %(vendor)s::uuid and experience_id is null""", db.VENDOR)
            for band, lo, hi in _ranges(body.seasons):
                write("""insert into spreeblick.seasons (vendor_id, band, month_from, month_to)
                         values (%(vendor)s::uuid, %(b)s, %(lo)s, %(hi)s)""",
                      {**db.VENDOR, "b": band, "lo": lo, "hi": hi})
            audit("seasons", body.seasons)

        return _read(write)
