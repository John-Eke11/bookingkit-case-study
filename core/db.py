"""Pooled Postgres access, advisory locks, and the month-range guard."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from contextlib import contextmanager
from typing import Any

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from core import config
from core.errors import OutOfRange

_pool = ConnectionPool(
    conninfo=config.DATABASE_URL,
    min_size=1,
    max_size=10,
    max_idle=300,
    kwargs={"row_factory": dict_row},
    open=False,
)
_opened = False


def _ensure_open() -> ConnectionPool:
    global _opened
    if not _opened:
        _pool.open()
        _opened = True
    return _pool


def close_pool() -> None:
    global _opened
    if _opened:
        _pool.close()
        _opened = False


def json_dumps(value: Any) -> str:
    """Serialise for a jsonb parameter."""
    return json.dumps(jsonable(value), default=str)


def jsonable(value: Any) -> Any:
    """Decimal/date/UUID -> JSON-safe."""
    from decimal import Decimal
    from uuid import UUID

    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    return value


def query(sql: str, params: dict | None = None) -> list[dict]:
    with _ensure_open().connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params or {})
        return [jsonable(r) for r in cur.fetchall()]


def query_one(sql: str, params: dict | None = None) -> dict | None:
    rows = query(sql, params)
    return rows[0] if rows else None


def execute(sql: str, params: dict | None = None) -> list[dict]:
    """One writing statement; returns RETURNING rows."""
    with _ensure_open().connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params or {})
        return [jsonable(r) for r in cur.fetchall()] if cur.description else []


@contextmanager
def transaction():
    """Several writes committed together or not at all."""
    with _ensure_open().connection() as conn, conn.cursor() as cur:
        def write(sql: str, params: dict | None = None) -> list[dict]:
            cur.execute(sql, params or {})
            return [jsonable(r) for r in cur.fetchall()] if cur.description else []

        yield write


def _advisory_lock_key(namespace: str, key: str) -> int:
    """Signed 64-bit key; the namespace prefix avoids cross-caller collisions."""
    digest = hashlib.sha256(f"{namespace}:{key}".encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big", signed=True)


@contextmanager
def advisory_lock(namespace: str, key: str):
    """Session-level lock on a dedicated connection."""
    import psycopg

    lock_key = _advisory_lock_key(namespace, key)
    conn = psycopg.connect(config.DATABASE_URL, row_factory=dict_row)
    conn.autocommit = True
    try:
        with conn.cursor() as cur:
            cur.execute("select pg_advisory_lock(%(k)s)", {"k": lock_key})
        yield
    finally:
        try:
            with conn.cursor() as cur:
                cur.execute("select pg_advisory_unlock(%(k)s)", {"k": lock_key})
        finally:
            conn.close()


VENDOR = {"vendor": config.VENDOR_ID}


def assert_in_range(year, month) -> tuple[int, int]:
    """Validate a year/month pair or raise OutOfRange."""
    try:
        y, m = int(year), int(month)
    except (TypeError, ValueError):
        raise OutOfRange(year, month) from None
    if y not in config.YEARS or m not in config.MONTHS:
        raise OutOfRange(year, month)
    return y, m


def month_start(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}-01"


def baseline_for(year: int, month: int) -> tuple[int, int]:
    """Same month, one year earlier. Only 2027 is plannable."""
    b = year - 1
    if b not in config.YEARS:
        raise OutOfRange(b, month)
    return b, month


def data_version(year: int, month: int, experience_ids: list[str] | None = None) -> str:
    """Cache key that changes with the data. The cast and coalesce are both required."""
    row = query_one(
        """
        select coalesce(max(b.created_at)::text, 'none') || ':' || count(*)::text as v
          from spreeblick.bookings b
          join spreeblick.dates d on d.id = b.date_id
         where extract(year  from d.start_at) = %(y)s
           and extract(month from d.start_at) = %(m)s
           and (%(ids)s::uuid[] is null or d.experience_id = any(%(ids)s::uuid[]))
        """,
        {"y": year, "m": month, "ids": experience_ids or None},
    )
    return row["v"]


def filters_hash(resolved: dict) -> str:
    """Stable hash of a resolved filter set; sort_keys makes key order irrelevant."""
    canonical = json.dumps(resolved, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()
