"""Put the account back to its starting data, or save the current data as that start.

    python -m scripts.reset_seed snapshot     save the current setup to scripts/seed/spreeblick.json
    python -m scripts.reset_seed restore --yes

Restore brings back the setup tables row for row, removes rows added since, and erases plans,
plan runs and the audit log. Past bookings are kept; bookings on planned appointments are removed.
"""
import json
import sys
from pathlib import Path

from core import db

SNAPSHOT = Path(__file__).parent / "seed" / "spreeblick.json"

# Parents first; restored in this order and cleared in reverse.
TABLES = {
    "vendors": "id", "channels": "id", "rules": "id", "seasons": "id", "experiences": "id",
    "experience_settings": "experience_id", "price_lists": "id", "prices": "id",
    "date_series": "id", "dates": "id", "channel_allocations": "id", "goals": "id",
    "notes": "id",
}


def snapshot() -> int:
    data = {t: db.query(f"select * from spreeblick.{t} order by {k}") for t, k in TABLES.items()}
    SNAPSHOT.parent.mkdir(exist_ok=True)
    SNAPSHOT.write_text(json.dumps(data, indent=0, sort_keys=True, default=str))
    return sum(len(rows) for rows in data.values())


def restore(data: dict | None = None) -> dict[str, int]:
    """Make the setup tables equal to the snapshot, in one transaction."""
    data = data or json.loads(SNAPSHOT.read_text())
    counts = {}
    with db.transaction() as write:
        write("delete from spreeblick.plan_runs")
        write("delete from spreeblick.plans")
        write("delete from spreeblick.audit_log")
        write("""delete from spreeblick.bookings b using spreeblick.dates d
                  where d.id = b.date_id and extract(year from d.start_at) > 2026""")

        for table, key in reversed(TABLES.items()):
            keep = [str(r[key]) for r in data[table]]
            write(f"delete from spreeblick.{table} where not ({key}::text = any(%(k)s))",
                  {"k": keep})

        for table, key in TABLES.items():
            cols = [r["column_name"] for r in write(
                """select column_name from information_schema.columns
                    where table_schema = 'spreeblick' and table_name = %(t)s
                    order by ordinal_position""", {"t": table})]
            updates = ", ".join(f"{c} = excluded.{c}" for c in cols if c != key)
            write(f"""insert into spreeblick.{table}
                      select * from jsonb_populate_recordset(null::spreeblick.{table}, %(rows)s::jsonb)
                      on conflict ({key}) do update set {updates}""",
                  {"rows": json.dumps(data[table], default=str)})
            counts[table] = len(data[table])
    return counts


if __name__ == "__main__":
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    try:
        if command == "snapshot":
            print(f"saved {snapshot()} rows to {SNAPSHOT}")
        elif command == "restore" and "--yes" in sys.argv:
            for table, n in restore().items():
                print(f"{table:22} {n}")
        else:
            print(__doc__)
            sys.exit(1)
    finally:
        db.close_pool()
