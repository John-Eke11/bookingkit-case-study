"""Layer 1: the season's default price list per experience and month."""
from core import db

DEFAULT_SEASON_MAP = {"low": "off_peak", "mid": "standard", "high": "peak"}


def bands_by_month(experience_id: str | None = None) -> dict[int, str | None]:
    """The season band of each month for an experience; its own bands win over the account's."""
    rows = db.query(
        """select band, experience_id, month_from, month_to
             from spreeblick.seasons
            where vendor_id = %(v)s::uuid
              and (experience_id is null or experience_id = %(e)s::uuid)""",
        {"v": db.VENDOR["vendor"], "e": experience_id},
    )

    def covers(r: dict, month: int) -> bool:
        lo, hi = r["month_from"], r["month_to"]
        return lo <= month <= hi if lo <= hi else (month >= lo or month <= hi)

    out = {}
    for month in range(1, 13):
        matches = [r for r in rows if covers(r, month)]
        chosen = [r for r in matches if r["experience_id"] is not None] or matches
        out[month] = chosen[0]["band"] if chosen else None
    return out


def band_for(month: int, experience_id: str | None = None) -> str | None:
    """The season band for an experience and month."""
    return bands_by_month(experience_id)[month]


def season_map(experience_id: str) -> dict:
    row = db.query_one(
        "select season_map from spreeblick.experience_settings "
        "where experience_id = %(e)s::uuid",
        {"e": experience_id},
    )
    return (row or {}).get("season_map") or DEFAULT_SEASON_MAP


def baseline_for(experience_id: str, month: int) -> dict | None:
    """The default price list for one experience in one month."""
    band = band_for(month, experience_id)
    if band is None:
        return None
    kind = season_map(experience_id).get(band)
    if kind is None:
        return None
    return {"band": band, "target_kind": kind}


def price_lists(experience_id: str, year: int, month: int) -> list[str]:
    """The price lists an experience's slots use in one month."""
    rows = db.query(
        """select distinct price_list from spreeblick.history
            where experience_id = %(e)s::uuid
              and extract(year from local_date) = %(y)s
              and extract(month from local_date) = %(m)s""",
        {"e": experience_id, "y": year, "m": month},
    )
    return sorted(r["price_list"] for r in rows)


def adult_prices(experience_id: str) -> dict[str, float]:
    """The adult price of each of an experience's price lists."""
    return {r["kind"]: float(r["value"]) for r in db.query(
        """select pl.kind, p.value from spreeblick.price_lists pl
             join spreeblick.prices p on p.price_list_id = pl.id
            where pl.experience_id = %(e)s::uuid and p.entry_unit = 'ADULT'""",
        {"e": experience_id})}


def current_kind(experience_id: str, year: int, month: int) -> str | None:
    """The price list the planned month currently uses."""
    kinds = price_lists(experience_id, year, month)
    return kinds[0] if len(kinds) == 1 else None
