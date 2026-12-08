"""Interest in features that are coming: opens of their previews, and what operators ask Luke for."""
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from core import db

router = APIRouter(prefix="/api", tags=["interest"])

DAILY_CAP = 500


class Interest(BaseModel):
    feature: Literal["analyze", "luke"]
    message: str | None = Field(default=None, max_length=1000)


@router.post("/interest", status_code=201)
def record(body: Interest) -> dict:
    message = (body.message or "").strip() or None
    if message and body.feature != "luke":
        raise HTTPException(400, {"error": "message_not_accepted",
                                  "detail": "only Luke takes a message"})
    today = db.query_one(
        """select count(*)::int as n from spreeblick.feature_interest
            where vendor_id = %(vendor)s::uuid and created_at > now() - interval '1 day'""",
        db.VENDOR)
    if today["n"] >= DAILY_CAP:
        raise HTTPException(429, {"error": "rate_limited",
                                  "detail": "too many entries today; try again tomorrow"})
    row = db.execute(
        """insert into spreeblick.feature_interest (vendor_id, feature, kind, message)
           values (%(vendor)s::uuid, %(f)s, %(k)s, %(m)s)
           returning id, feature, kind, created_at""",
        {**db.VENDOR, "f": body.feature, "k": "message" if message else "opened",
         "m": message})[0]
    return {"recorded": True, **row}


@router.get("/interest")
def summary() -> dict:
    """How often each preview was opened, and every message to Luke, newest first."""
    opens = db.query(
        """select feature, count(*)::int as opens from spreeblick.feature_interest
            where vendor_id = %(vendor)s::uuid and kind = 'opened'
            group by feature order by feature""", db.VENDOR)
    messages = db.query(
        """select id, message, created_at from spreeblick.feature_interest
            where vendor_id = %(vendor)s::uuid and kind = 'message'
            order by created_at desc""", db.VENDOR)
    return {"opens": opens, "messages": messages}
