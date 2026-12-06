import pytest

from core import db as _db


@pytest.fixture(scope="session", autouse=True)
def _close_pool():
    yield
    _db.close_pool()


@pytest.fixture(scope="session")
def pipeline():
    """The June 2026 -> June 2027 engine run, computed once."""
    from metrics import sales
    from rules import comparable_slots, performance, precedence, rollup, season

    YB, YP, M = 2026, 2027, 6
    exps = _db.query("select id, title, caution from spreeblick.experiences order by title")
    caution_by = {e["id"]: e["caution"] for e in exps}
    comparable, slot_counts, gates = set(), {}, {}

    q = """select distinct weekday, slot_time from spreeblick.history
            where experience_id=%(e)s::uuid and extract(year from local_date)=%(y)s
              and extract(month from local_date)=%(m)s"""
    for e in exps:
        g = comparable_slots.changed_since_baseline(
            _db.query(q, {"e": e["id"], "y": YB, "m": M}),
            _db.query(q, {"e": e["id"], "y": YP, "m": M}),
        )
        comparable |= set(g["matched"])
        slot_counts[e["id"]] = len(g["matched"])
        gates[e["title"]] = g

    channels_by = {m["experience_id"]: m["channel_count"]
                   for m in sales.experience_metrics(YB, M)}
    slots = sales.slot_metrics(YB, M)
    candidates = performance.evaluate(slots, comparable, caution_by, channels_by)
    kept, superseded = precedence.select(candidates)

    season_cands = []
    for e in exps:
        b = season.baseline_for(e["id"], M)
        cur = season.current_kind(e["id"], YP, M)
        if b and cur and b["target_kind"] != cur:
            season_cands.append({
                "rule_code": "season_baseline", "experience_id": e["id"],
                "experience": e["title"], "weekday": "*", "slot_time": "*",
                "caution": e["caution"], "action_type": "assign_price_list",
                "payload": {"target_kind": b["target_kind"]}, "evidence": {}})

    return {
        "experiences": exps, "slots": slots, "gates": gates,
        "candidates": candidates, "kept": kept, "superseded": superseded,
        "rolled": rollup.promote(kept, slot_counts),
        "season_candidates": season_cands, "slot_counts": slot_counts,
        "channels_by": channels_by, "caution_by": caution_by,
    }


@pytest.fixture
def rollback_db(monkeypatch):
    """Route every db call through one connection whose transaction is rolled back.

    Each db.transaction() becomes a savepoint inside it, so code under test commits as it
    would in production while nothing reaches the database.
    """
    from contextlib import contextmanager

    import psycopg
    from psycopg.rows import dict_row

    from core import config

    conn = psycopg.connect(config.DATABASE_URL, row_factory=dict_row)

    def query(sql, params=None):
        with conn.cursor() as cur:
            cur.execute(sql, params or {})
            return [_db.jsonable(r) for r in cur.fetchall()] if cur.description else []

    @contextmanager
    def transaction():
        with conn.transaction():
            yield query

    monkeypatch.setattr(_db, "query", query)
    monkeypatch.setattr(_db, "execute", query)
    monkeypatch.setattr(_db, "transaction", transaction)
    try:
        yield query
    finally:
        conn.rollback()
        conn.close()
