"""The CI eval gate: run each eval several times, vote per case, compare with thresholds.

Usage: python -m eval.gate [--repeats N]

A model at temperature 0 still varies between calls, so one run can fail a sound prompt or
pass a broken one. Each case is decided by majority over the repeats, and the thresholds in
eval/thresholds.json apply to the voted results. Exit code 1 means a threshold was missed.

Cases listed as `known_weak` are below a reliable pass rate today. They count toward
accuracy but not toward missed or false alarms; every other case must pass. Taking a case
off that list raises the bar.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import db  # noqa: E402
from eval import run as grounder_eval  # noqa: E402
from eval import run_reviewer as reviewer_eval  # noqa: E402

THRESHOLDS = pathlib.Path(__file__).parent / "thresholds.json"


def _vote(runs: list[list[dict]]) -> list[dict]:
    """Per case: ok if it was ok in more than half the runs."""
    voted = []
    for i, first in enumerate(runs[0]):
        oks = [run[i]["ok"] for run in runs]
        voted.append({**first, "ok": sum(oks) * 2 > len(oks), "ok_runs": sum(oks)})
    return voted


def _repeat(fn, n: int) -> list[list[dict]]:
    with ThreadPoolExecutor(max_workers=n) as pool:
        return [res for res, _ in pool.map(lambda _: fn(), range(n))]


def _check(name: str, voted: list[dict], runs: list[list[dict]], t: dict,
           is_bad_case) -> bool:
    n = len(voted)
    correct = sum(r["ok"] for r in voted)
    weak = set(t.get("known_weak", []))
    failed = [r for r in voted if not r["ok"] and r["id"] not in weak]
    missed = [r for r in failed if is_bad_case(r)]
    false_alarms = [r for r in failed if not is_bad_case(r)]
    per_run = [sum(r["ok"] for r in run) for run in runs]

    checks = [
        (f"accuracy {correct}/{n} >= {t['min_accuracy']:.0%}", correct / n >= t["min_accuracy"]),
        (f"missed bad cases {len(missed)} <= {t['max_missed']}", len(missed) <= t["max_missed"]),
        (f"false alarms {len(false_alarms)} <= {t['max_false_alarms']}",
         len(false_alarms) <= t["max_false_alarms"]),
    ]
    print(f"\n== {name}   per-run: {per_run}/{n}   voted: {correct}/{n}")
    for r in voted:
        if r["ok_runs"] < len(runs) or r["id"] in weak:
            tag = "known weak" if r["id"] in weak else "unstable  "
            print(f"   {tag} {r['id']:<36} ok in {r['ok_runs']}/{len(runs)} runs")
    for label, ok in checks:
        print(f"   [{'PASS' if ok else 'FAIL'}] {label}")
    for r in missed:
        print(f"   missed: {r['id']}")
    for r in false_alarms:
        print(f"   false alarm: {r['id']}")
    return all(ok for _, ok in checks)


def main(repeats: int | None = None) -> int:
    t = json.loads(THRESHOLDS.read_text())
    n = repeats or t["repeats"]

    g_runs = _repeat(grounder_eval.evaluate, n)
    r_runs = _repeat(reviewer_eval.evaluate, n)

    results = [
        _check("grounder", _vote(g_runs), g_runs, t["grounder"],
               lambda r: r["expect"] is False),
        _check("reviewer", _vote(r_runs), r_runs, t["reviewer"],
               lambda r: r["expect_kind"] is not None),
    ]
    ok = all(results)
    print(f"\nEVAL GATE: {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--repeats", type=int)
    a = p.parse_args()
    try:
        raise SystemExit(main(a.repeats))
    finally:
        db.close_pool()
