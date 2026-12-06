"""Deterministic checks on a planner response, before any model reviews it."""
from __future__ import annotations

import re
from typing import Any

# Digit-bearing tokens only. Word numbers ("one or two sentences") are prose, not claims.
_NUMERAL = re.compile(r"\d+(?:[.,]\d+)?")
# A slot time is a label, not a claim: "14:00" must not read as the numerals 14 and 0.
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b")


def _ids(items: list[dict], key: str = "candidate_id") -> set[str]:
    return {str(i[key]) for i in items if i.get(key) is not None}


def completeness(candidates: list[dict], selected: list[dict],
                 dropped: list[dict]) -> list[str]:
    """Candidate ids the planner accounted for in neither list.

    A model reviews what is in front of it and will not reliably notice something absent,
    so this runs first and costs nothing.
    """
    accounted = _ids(selected) | _ids(dropped)
    return sorted({str(c["candidate_id"]) for c in candidates} - accounted)


def double_counted(selected: list[dict], dropped: list[dict]) -> list[str]:
    """Candidate ids the planner both selected and dropped."""
    return sorted(_ids(selected) & _ids(dropped))


def invented_selections(candidates: list[dict], selected: list[dict]) -> list[str]:
    """Selected ids that were never offered."""
    offered = {str(c["candidate_id"]) for c in candidates}
    return sorted(_ids(selected) - offered)


def altered_payloads(candidates: list[dict], selected: list[dict]) -> list[dict]:
    """Selected items whose payload differs from the candidate's."""
    by_id = {str(c["candidate_id"]): c for c in candidates}
    out = []
    for s in selected:
        cid = str(s.get("candidate_id"))
        if cid in by_id and "payload" in s and s["payload"] != by_id[cid]["payload"]:
            out.append({"candidate_id": cid, "offered": by_id[cid]["payload"],
                        "returned": s["payload"]})
    return out


def _acceptable(value: Any) -> set[str]:
    """The string forms a figure may legitimately take in prose."""
    try:
        f = float(value)
    except (TypeError, ValueError):
        return set()
    forms = {f, round(f, 4), round(f, 2), round(f, 1)}
    if abs(f) <= 1:                      # a ratio may be stated as a percentage
        forms |= {round(f * 100), round(f * 100, 1), round(f * 100, 2)}
    forms |= {abs(f)}
    out = set()
    for n in forms:
        out.add(f"{n:g}")
        if float(n).is_integer():
            out.add(str(int(n)))
    return out


def _figures(obj: Any) -> list[Any]:
    if isinstance(obj, dict):
        return [v for val in obj.values() for v in _figures(val)]
    if isinstance(obj, list):
        return [v for val in obj for v in _figures(val)]
    return [obj] if isinstance(obj, (int, float)) and not isinstance(obj, bool) else []


def invented_numerals(text: str, sources: list[Any]) -> list[str]:
    """Numerals in `text` that no supplied figure can account for."""
    allowed: set[str] = set()
    for value in _figures(sources):
        allowed |= _acceptable(value)

    found = []
    for token in _NUMERAL.findall(_CLOCK.sub(" ", text or "")):
        norm = token.replace(",", "")
        try:
            canonical = f"{float(norm):g}"
        except ValueError:
            continue
        if canonical not in allowed and norm not in allowed:
            found.append(token)
    return sorted(set(found))


def unjustified(selected: list[dict], dropped: list[dict]) -> list[dict]:
    """Items carrying no justification text at all."""
    out = []
    for s in selected:
        if not (s.get("reasoning") or "").strip():
            out.append({"candidate_id": str(s.get("candidate_id")), "list": "selected",
                        "what": "selected with no reasoning"})
    for d in dropped:
        if not (d.get("why") or "").strip():
            out.append({"candidate_id": str(d.get("candidate_id")), "list": "dropped",
                        "what": "dropped with no reason"})
    return out


def figureless(selected: list[dict]) -> list[str]:
    """Selected ids whose reasoning cites no figure.

    invented_numerals only fires on numerals that are present, so prose carrying none
    ("this underperforms") satisfies every support check while saying nothing the operator
    can check. Asking what is absent is a separate question from asking what is wrong.
    """
    out = []
    for s in selected:
        text = _CLOCK.sub(" ", s.get("reasoning") or "")
        if not _NUMERAL.search(text):
            out.append(str(s.get("candidate_id")))
    return sorted(out)


# The operator configured the season map; applying it is not a judgement call.
NON_DISCRETIONARY = {"season_baseline"}


def wrongly_dropped(candidates: list[dict], dropped: list[dict]) -> list[str]:
    """Non-discretionary candidate ids the planner declined."""
    mandatory = {str(c["candidate_id"]) for c in candidates
                 if c.get("rule_code") in NON_DISCRETIONARY}
    return sorted(mandatory & _ids(dropped))


def check(candidates: list[dict], response: dict,
          insights: list[dict] | None = None) -> dict:
    """Run every deterministic check. Returns {ok, problems}.

    A selected item may cite its candidate's evidence, its payload (prices and move
    percentages the guardrails computed) and the insights for that experience -- which is
    exactly what prompts/planner.md permits. Narrowing it to evidence alone rejected every
    valid plan.
    """
    selected = [s for e in response.get("by_experience", []) for s in e.get("selected", [])]
    dropped = [d for e in response.get("by_experience", []) for d in e.get("dropped", [])]
    by_id = {str(c["candidate_id"]): c for c in candidates}

    problems = []
    for cid in completeness(candidates, selected, dropped):
        problems.append({"kind": "omission", "candidate_id": cid,
                         "what": "accounted for in neither selected nor dropped"})
    for cid in double_counted(selected, dropped):
        problems.append({"kind": "omission", "candidate_id": cid,
                         "what": "appears in both selected and dropped",
                         "fix": f"decide {cid} one way and remove the other entry"})
    for cid in invented_selections(candidates, selected):
        problems.append({"kind": "invented_action", "candidate_id": cid,
                         "what": "selected an id that was never offered"})
    for a in altered_payloads(candidates, selected):
        problems.append({"kind": "altered_payload", **a,
                         "what": "payload differs from the candidate's"})

    for u in unjustified(selected, dropped):
        problems.append({"kind": "unjustified", **u})
    for cid in figureless(selected):
        problems.append({"kind": "no_figure_cited", "candidate_id": cid,
                         "what": "reasoning cites no figure; name the number it rests on"})

    for cid in wrongly_dropped(candidates, dropped):
        problems.append({"kind": "dropped_non_discretionary", "candidate_id": cid,
                         "what": "a season_baseline candidate is the operator's own "
                                 "configured policy and may not be dropped",
                         "fix": f"move {cid} from dropped into selected and write its "
                                f"reasoning as the season map applied: name the band, "
                                f"the price before and after, and the move percent "
                                f"from its payload"})

    for s in selected:
        cid = str(s.get("candidate_id"))
        cand = by_id.get(cid)
        if cand is None:
            continue
        allowed_sources = [cand.get("evidence", {}), cand.get("payload", {})]
        for ins in (insights or []):
            if ins.get("experience_id") == cand.get("experience_id") and ins.get("grounded"):
                allowed_sources.append(ins.get("figures_used", {}))
        bad = invented_numerals(s.get("reasoning", ""), allowed_sources)
        if bad:
            problems.append({"kind": "unsupported_figure", "candidate_id": cid,
                             "what": f"numerals not in the evidence: {', '.join(bad)}"})

    return {"ok": not problems, "problems": problems}
