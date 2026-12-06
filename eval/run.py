"""Run the grounding eval set and print a pass rate. Usage: python -m eval.run [--model ID]"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from collections import Counter, defaultdict

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import bedrock  # noqa: E402
import config  # noqa: E402
import db  # noqa: E402

CASES = pathlib.Path(__file__).parent / "grounding.json"
PROMPT = pathlib.Path(__file__).parent.parent / "prompts" / "grounder.md"

def schema(reasoning_first: bool) -> dict:
    """Field order is generation order, so a verdict written first cannot be conditioned
    on the reasoning that follows it. Kept switchable so the claim can be measured."""
    props = {"pass": {"type": "boolean"},
             "offending": {"type": ["string", "null"]},
             "why": {"type": ["string", "null"]}}
    order = ["pass", "offending", "why"]
    if reasoning_first:
        props = {"reasoning": {"type": "string"}, **props}
        order = ["reasoning", *order]
    return {"type": "object", "properties": props,
            "required": order, "additionalProperties": False}


def run(model: str | None = None, only: str | None = None,
        reasoning_first: bool = True) -> int:
    cases = json.loads(CASES.read_text())["cases"]
    if only:
        cases = [c for c in cases if c["origin"] == only]
    system = PROMPT.read_text()
    if model:
        config.MODEL_FOR_ROLE["grounder"] = model

    sch = schema(reasoning_first)
    results, by_kind, tokens, latency = [], defaultdict(Counter), Counter(), []
    for c in cases:
        user = (f"SOURCE_VALUES: {json.dumps(c['source_values'])}\n"
                f"NARRATIVE: \"{c['narrative']}\"")
        try:
            out = bedrock.converse("grounder", system, user, sch,
                                   max_tokens=400, workflow="analyze")
            got = bool(out["data"]["pass"])
            ok = got == c["expect"]
            tokens["in"] += out["usage"].get("inputTokens", 0)
            tokens["out"] += out["usage"].get("outputTokens", 0)
            latency.append(out["latency_ms"])
            err = None
        except Exception as e:  # noqa: BLE001
            got, ok, err = None, False, str(e)[:80]

        by_kind[c["kind"]][ok] += 1
        results.append({**c, "got": got, "ok": ok, "error": err})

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
    p.add_argument("--no-reasoning-first", action="store_true")
    a = p.parse_args()
    try:
        raise SystemExit(run(a.model, a.only, not a.no_reasoning_first))
    finally:
        db.close_pool()
