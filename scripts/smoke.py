"""Post-deploy smoke check: wait for the deployed commit, then read each surface once.

Usage: python scripts/smoke.py --base-url URL [--commit SHA] [--timeout SECONDS]

The free Render instance sleeps and a deploy takes minutes, so the check polls /health
until the server answers with the expected commit, up to the timeout, rather than sleeping
a fixed time. Exit code 1 means the deploy is not serving correctly.
"""
from __future__ import annotations

import argparse
import sys
import time

import httpx


def wait_for(check, timeout: float, interval: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(interval)
    return check()


def main(base_url: str, commit: str | None, timeout: float) -> int:
    client = httpx.Client(base_url=base_url.rstrip("/"), timeout=60)
    last: dict = {}

    def live() -> bool:
        try:
            last.update(client.get("/health").json())
        except (httpx.HTTPError, ValueError):
            return False
        return (last.get("status") == "ok" and last.get("database") == "up"
                and (commit is None or last.get("commit") == commit))

    if not wait_for(live, timeout):
        print(f"FAIL /health never reported the expected deploy within {timeout:.0f}s: "
              f"last answer {last or 'none'}, expected commit {commit}")
        return 1
    print(f"ok   /health  commit {last.get('commit')}")

    checks = [
        ("/api/dashboard", {"year": 2026, "month": 6}, lambda b: b["experiences"]),
        ("/api/dashboard", {"year": 2027, "month": 6}, lambda b: "experiences" in b),
        ("/api/goals", {"year": 2027, "month": 6}, lambda b: "goals" in b),
        ("/api/history", {"year": 2026, "month": 6, "page": 1, "page_size": 5},
         lambda b: b["rows"]),
    ]
    failed = 0
    for path, params, holds in checks:
        resp = client.get(path, params=params)
        ok = resp.status_code == 200 and bool(holds(resp.json()))
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {path} {params} -> {resp.status_code}")
    return 1 if failed else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--base-url", required=True)
    p.add_argument("--commit")
    p.add_argument("--timeout", type=float, default=900)
    a = p.parse_args()
    sys.exit(main(a.base_url, a.commit, a.timeout))
