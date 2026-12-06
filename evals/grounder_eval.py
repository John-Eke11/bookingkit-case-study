"""Run the grounding eval set and print a pass rate. Usage: python -m evals.grounder_eval [--model ID]"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from collections import Counter, defaultdict

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from agents import models, telemetry
from agents.insights_workflow import grounder_input  # noqa: E402
from agents.schemas import Verdict, VerdictWithReasoning  # noqa: E402
from core import config  # noqa: E402
from core import db  # noqa: E402

telemetry.ENABLED = False

CASES = pathlib.Path(__file__).parent / "datasets" / "grounding.json"
PROMPT = pathlib.Path(__file__).parent.parent / "prompts" / "grounder.md"

def schema(reasoning_first: bool):
    """Field order is generation order, so a verdict written first cannot be conditioned
    on the reasoning that follows it. Kept switchable so the claim stays measurable."""
    return VerdictWithReasoning if reasoning_first else Verdict


def evaluate(model: str | None = None, only: str | None = None,
             reasoning_first: bool = False) -> tuple[list[dict], dict]:
    """One pass over the cases. Returns per-case results and token/latency totals."""
    cases = json.loads(CASES.read_text())["cases"]
    if only:
        cases = [c for c in cases if c["origin"] == only]
    system = PROMPT.read_text()
    if model:
        config.MODEL_FOR_ROLE["grounder"] = model

    sch = schema(reasoning_first)
    results, tokens, latency = [], Counter(), []
    for c in cases:
        user = grounder_input(c["source_values"], c["narrative"])
        t0 = time.monotonic()
        try:
            out = models.invoke("grounder", sch, [("system", system), ("human", user)],
                             workflow="analyze", include_raw=True)
            latency.append(int((time.monotonic() - t0) * 1000))
            if out["parsing_error"] is not None or out["parsed"] is None:
                raise ValueError(f"unparseable: {out['parsing_error']}")
            got = bool(out["parsed"].passed)
            ok = got == c["expect"]
            usage = getattr(out["raw"], "usage_metadata", None) or {}
            tokens["in"] += usage.get("input_tokens") or 0
            tokens["out"] += usage.get("output_tokens") or 0
            err = None
        except Exception as e:  # noqa: BLE001
            got, ok, err = None, False, str(e)[:80]

        results.append({**c, "got": got, "ok": ok, "error": err})

    return results, {"tokens": tokens, "latency": latency}


def run(model: str | None = None, only: str | None = None,
        reasoning_first: bool = False) -> int:
    results, stats = evaluate(model, only, reasoning_first)
    tokens, latency, by_kind = stats["tokens"], stats["latency"], defaultdict(Counter)
    for r in results:
        by_kind[r["kind"]][r["ok"]] += 1

    # A missed expect=false is the serious failure: the grounder waved something through.
    missed = [r for r in results if not r["ok"] and r["expect"] is False]
    over = [r for r in results if not r["ok"] and r["expect"] is True]

    print(f"model: {config.MODEL_FOR_ROLE['grounder']}   cases: {len(results)}   "
          f"reasoning_first: {reasoning_first}")
    print(f"pass rate: {sum(r['ok'] for r in results)}/{len(results)}")
    print(f"tokens: {tokens['in']} in / {tokens['out']} out   "
          f"median latency: {sorted(latency)[len(latency)//2] if latency else 0} ms")

    print("\nby failure kind:")
    for kind in sorted(by_kind):
        c_ok, c_no = by_kind[kind][True], by_kind[kind][False]
        print(f"  {kind:<30} {c_ok}/{c_ok + c_no}")

    if missed:
        print(f"\nWAVED THROUGH ({len(missed)}) -- the serious direction:")
        for r in missed:
            print(f"  {r['id']:<30} {r['error'] or 'said pass'}")
    if over:
        print(f"\nOVER-STRICT ({len(over)}):")
        for r in over:
            print(f"  {r['id']:<30} {r['error'] or 'said fail'}")

    # §7.1 ship gate: every labelled failure must be caught.
    gate = not missed
    print(f"\nSHIP GATE (catches every labelled failure): {'PASS' if gate else 'FAIL'}")
    return 0 if gate else 1


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--model")
    p.add_argument("--only", choices=["spec", "probe", "perturbation"])
    # Off by default: the eval scores the schema production ships. The flag reruns the
    # field-order experiment that chose it.
    p.add_argument("--reasoning-first", action="store_true")
    a = p.parse_args()
    try:
        raise SystemExit(run(a.model, a.only, a.reasoning_first))
    finally:
        db.close_pool()
