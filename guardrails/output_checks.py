"""Deterministic checks on a planner response."""
from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

# Numerals in text.
_NUMERAL = re.compile(r"\d+(?:[.,]\d+)?")
# Clock times, ignored as numerals.
_CLOCK = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d{1,2}(?::\d{2})?\s?[ap]\.?m\b\.?", re.IGNORECASE)
# Internal field and rule names, which the operator never sees.
_INTERNAL_NAME = re.compile(r"\b[a-z]+(?:_[a-z0-9]+)+\b|\b(?:non-)?droppable\b|\bpeer mean\b",
                            re.IGNORECASE)
# The reader named in the third person; text speaks to her as "you".
_THIRD_PERSON = re.compile(
    r"\b(?:the\s+)?operators?(?:'s|\u2019s)?\b|\bthe\s+owner(?:'s|\u2019s)?\b", re.IGNORECASE)
# Counts written as words of things the data counts, which cite a figure as digits do.
_WORD_VALUE = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten".split(), start=1)}
_NUMBER_WORD = re.compile(
    rf"\b({'|'.join(_WORD_VALUE)})\s+(?:\w+\s+)?"
    r"(?:channels?|bookings?|days?|seats?)\b", re.IGNORECASE)
# Words saying which way a figure moved.
_RISE = re.compile(r"\b(?:rises?|raised?|raises|increase[sd]?|higher)\b", re.IGNORECASE)
_FALL = re.compile(r"\b(?:drops?|falls?|cuts?|decrease[sd]?|lower\w*|reduc\w*|down)\b",
                   re.IGNORECASE)


def _ids(items: list[dict], key: str = "candidate_id") -> set[str]:
    return {str(i[key]) for i in items if i.get(key) is not None}


def completeness(candidates: list[dict], selected: list[dict],
                 dropped: list[dict]) -> list[str]:
    """Candidate ids in neither the selected nor the dropped list."""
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


def _half_up(d: Decimal, places: int) -> float:
    return float(d.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP))


def _acceptable(value: Any) -> set[str]:
    """The ways a figure may be written in prose, without its sign."""
    try:
        f = abs(float(value))
    except (TypeError, ValueError):
        return set()
    d = Decimal(str(f))
    forms = {f} | {round(f, k) for k in (4, 2, 1)} | {_half_up(d, k) for k in (4, 2, 1)}
    if f <= 1:                           # ratio as a percentage
        forms |= {round(f * 100, k) for k in (0, 1, 2)} | {_half_up(d * 100, k)
                                                         for k in (0, 1, 2)}
    else:                                # a whole number is a fair rounding
        forms |= {round(f), _half_up(d, 0)}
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


def _claims(text: str | None) -> Iterator[tuple[str, str]]:
    """(numeral, sentence) for each figure stated in text, counts in words included."""
    for sentence in re.split(r"(?<=[.!?])\s+", _CLOCK.sub(" ", text or "")):
        for token in _NUMERAL.findall(sentence):
            yield token, sentence
        for m in _NUMBER_WORD.finditer(sentence):
            yield str(_WORD_VALUE[m.group(1).lower()]), sentence


def invented_numerals(text: str, sources: list[Any]) -> list[str]:
    """Numerals in `text` that no supplied figure can account for. A figure from a
    negative value may not be described as a rise."""
    allowed: set[str] = set()
    falls: set[str] = set()
    for value in _figures(sources):
        (falls if value < 0 else allowed).update(_acceptable(value))

    found = []
    for token, sentence in _claims(text):
        norm = token.replace(",", "")
        try:
            keys = {norm, f"{float(norm):g}"}
        except ValueError:
            continue
        if keys & allowed:
            continue
        if keys & falls and not (_RISE.search(sentence) and not _FALL.search(sentence)):
            continue
        found.append(token)
    return sorted(set(found))


def internal_names(text: str | None, typed_names: Iterable[str] = ()) -> list[str]:
    """Internal field or rule names in text meant for the operator. Names people typed,
    such as experience titles and channel names, are not internal."""
    text = text or ""
    for name in typed_names:
        if name:
            text = re.sub(re.escape(name), " ", text, flags=re.IGNORECASE)
    return sorted({m.group(0) for m in _INTERNAL_NAME.finditer(text)})


def third_person(text: str | None) -> list[str]:
    """Where text calls its reader "the operator" or "the owner" instead of "you"."""
    return sorted({m.group(0) for m in _THIRD_PERSON.finditer(text or "")})


def without_dashes(text: str | None) -> str | None:
    """Text with em dashes removed: a range becomes a hyphen, a dash at either end or
    beside punctuation is dropped, and one between words becomes a comma."""
    if not text:
        return text
    t = re.sub(r"(\d)\s*\u2014\s*(\d)", r"\1-\2", text)
    t = re.sub(r"^\s*[\u2014\u2013]\s*|\s*[\u2014\u2013]\s*$", "", t)
    t = re.sub(r"([.,;:!?])\s*\u2014\s*", r"\1 ", t)
    t = re.sub(r"\s*\u2014\s*([.,;:!?])", r"\1", t)
    return re.sub(r"\s*\u2014\s*|\s+\u2013\s+", ", ", t)


def plain_text(text: str | None) -> str | None:
    """Text as the operator should read it: no em dashes, and "proposal" for the
    system's word "candidate"."""
    if not text:
        return text
    t = re.sub(r"\b([Cc])andidate(s?)\b",
               lambda m: ("P" if m.group(1) == "C" else "p") + "roposal" + m.group(2),
               text)
    return without_dashes(t)


def _operator_text(response: dict) -> list[tuple[str, Any, str | None]]:
    """(id key, id, text) for every field the operator reads."""
    out = []
    for e in response.get("by_experience", []):
        out.append(("experience_id", e.get("experience_id"), e.get("summary")))
        out.append(("experience_id", e.get("experience_id"), e.get("goal")))
        out += [("candidate_id", s.get("candidate_id"), s.get("reasoning"))
                for s in e.get("selected", [])]
        out += [("candidate_id", d.get("candidate_id"), d.get("why"))
                for d in e.get("dropped", [])]
    return out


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
    """Selected ids whose reasoning cites no figure."""
    out = []
    for s in selected:
        text = _CLOCK.sub(" ", s.get("reasoning") or "")
        if not (_NUMERAL.search(text) or _NUMBER_WORD.search(text)):
            out.append(str(s.get("candidate_id")))
    return sorted(out)


# Candidates the planner may not drop.
NON_DISCRETIONARY = {"season_baseline"}


def wrongly_dropped(candidates: list[dict], dropped: list[dict]) -> list[str]:
    """Non-discretionary candidate ids the planner declined."""
    mandatory = {str(c["candidate_id"]) for c in candidates
                 if c.get("rule_code") in NON_DISCRETIONARY}
    return sorted(mandatory & _ids(dropped))


def goal_notes(candidates: list[dict], response: dict, insights: list[dict] | None,
               goals: list[dict]) -> list[dict]:
    """A goal note for every experience with a goal, citing only that experience's figures."""
    by_exp = {str(e.get("experience_id")): e for e in response.get("by_experience", [])}
    problems = []
    for g in goals:
        eid = str(g["experience_id"])
        note = (by_exp.get(eid) or {}).get("goal") or ""
        if not note.strip():
            problems.append({"kind": "missing_goal_note", "experience_id": eid,
                             "what": f"{g['experience']} has a goal but no goal note",
                             "fix": "write its goal note from its GOALS entry"})
            continue
        sources = [g] + [[c.get("evidence", {}), c.get("payload", {})] for c in candidates
                         if str(c.get("experience_id")) == eid]
        sources += [i.get("figures_used", {}) for i in (insights or [])
                    if str(i.get("experience_id")) == eid and i.get("grounded")]
        bad = invented_numerals(note, sources)
        if bad:
            problems.append({"kind": "unsupported_figure", "experience_id": eid,
                             "what": f"goal note numerals not in its figures: {', '.join(bad)}"})
    return problems


def check(candidates: list[dict], response: dict,
          insights: list[dict] | None = None, typed_names: Iterable[str] = (),
          goals: Iterable[dict] = ()) -> dict:
    """Run every check. Returns {ok, problems}."""
    goals = list(goals)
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

    typed = {*typed_names, *(c.get("experience") or "" for c in candidates)}
    for key, ref, text in _operator_text(response):
        names = internal_names(text, typed)
        if names:
            problems.append({"kind": "internal_name", key: ref,
                             "what": f"uses internal names the operator does not know: "
                                     f"{', '.join(names)}",
                             "fix": "say what each one means in plain words"})
        third = third_person(text)
        if third:
            problems.append({"kind": "third_person", key: ref,
                             "what": f"calls the reader {', '.join(third)}",
                             "fix": "write to her as \"you\" and \"your\""})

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
        allowed_sources += [g for g in goals
                            if str(g["experience_id"]) == str(cand.get("experience_id"))]
        for ins in (insights or []):
            if ins.get("experience_id") == cand.get("experience_id") and ins.get("grounded"):
                allowed_sources.append(ins.get("figures_used", {}))
        bad = invented_numerals(s.get("reasoning", ""), allowed_sources)
        if bad:
            problems.append({"kind": "unsupported_figure", "candidate_id": cid,
                             "what": f"numerals not in the evidence: {', '.join(bad)}"})

    problems += goal_notes(candidates, response, insights, goals)
    return {"ok": not problems, "problems": problems}
