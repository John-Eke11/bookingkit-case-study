"""Run the reviewer eval set. Usage: python -m evals.reviewer_eval [--model ID]"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from agents import models, telemetry
from agents.recommend_workflow import reviewer_input  # noqa: E402
from agents.schemas import Review  # noqa: E402
from core import config  # noqa: E402
from core import db  # noqa: E402

telemetry.ENABLED = False

CASES = pathlib.Path(__file__).parent / "datasets" / "reviewer.json"
PROMPT = pathlib.Path(__file__).parent.parent / "prompts" / "reviewer.md"


def evaluate(model: str | None = None) -> tuple[list[dict], dict]:
    """One pass over the cases. Returns per-case results and token/latency totals."""
    doc = json.loads(CASES.read_text())
    shared, cases = doc["shared"], doc["cases"]
    system = PROMPT.read_text()
    if model:
        config.MODEL_FOR_ROLE["reviewer"] = model

    results, tokens, latency = [], {"in": 0, "out": 0}, []
    for c in cases:
        user = reviewer_input({**c, "SEASON": shared["SEASON"]}, c["PLAN"])
        t0 = time.monotonic()
        try:
            out = models.invoke("reviewer", Review,
                             [("system", system), ("human", user)],
                             include_raw=True)
            latency.append(int((time.monotonic() - t0) * 1000))
            if out["parsing_error"] is not None or out["parsed"] is None:
                raise ValueError(f"unparseable: {out['parsing_error']}")
            d: Review = out["parsed"]
            usage = getattr(out["raw"], "usage_metadata", None) or {}
            tokens["in"] += usage.get("input_tokens") or 0
            tokens["out"] += usage.get("output_tokens") or 0
            kinds = [p.kind for p in d.problems]
            if c["expect_kind"] is None:
                ok, got = d.passed is True, "pass" if d.passed else f"fail{kinds}"
            else:
                ok = d.passed is False and c["expect_kind"] in kinds
                got = "pass" if d.passed else f"fail{kinds}"
            err = None
        except Exception as e:  # noqa: BLE001
            ok, got, err = False, "error", str(e)[:90]
        results.append({**c, "ok": ok, "got": got, "error": err})

    return results, {"tokens": tokens, "latency": latency}


def run(model: str | None = None) -> int:
    results, stats = evaluate(model)
    tokens, latency = stats["tokens"], stats["latency"]

    missed = [r for r in results if not r["ok"] and r["expect_kind"]]
    false_alarms = [r for r in results if not r["ok"] and not r["expect_kind"]]

    print(f"model: {config.MODEL_FOR_ROLE['reviewer']}   cases: {len(results)}")
    print(f"pass rate: {sum(r['ok'] for r in results)}/{len(results)}")
    print(f"tokens: {tokens['in']} in / {tokens['out']} out   "
          f"median latency: {sorted(latency)[len(latency)//2] if latency else 0} ms\n")
    for r in results:
        mark = "ok  " if r["ok"] else "FAIL"
        print(f"  [{mark}] {r['id']:<34} expect={str(r['expect_kind']):<20} got={r['got'][:60]}")

    if missed:
        print(f"\nMISSED ({len(missed)}) -- a bad plan the reviewer let through:")
        for r in missed:
            print(f"  {r['id']:<34} {r['error'] or r['got']}")
    if false_alarms:
        print(f"\nFALSE ALARMS ({len(false_alarms)}) -- a sound plan it rejected:")
        for r in false_alarms:
            print(f"  {r['id']:<34} {r['error'] or r['got']}")

    gate = not missed
    print(f"\nSHIP GATE (catches every labelled bad plan): {'PASS' if gate else 'FAIL'}")
    return 0 if gate else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--model")
    a = p.parse_args()
    try:
        raise SystemExit(run(a.model))
    finally:
        db.close_pool()
