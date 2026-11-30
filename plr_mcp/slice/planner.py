"""SAVED DETERMINISTIC PLAN: the planner entry point for the slice. No LLM.

plr-mcp has no planner or agent of its own, so this slice does not pretend to
have one. saved_plan() loads a plan written by hand (fixtures/saved_plan.json)
and only checks it before proposing it:

  * the plan answers this request, and no other;
  * its steps are plr_setup_deck, plr_deck_state and plr_transfer, in that
    order, which is what the runner calls;
  * every source the plan cites was picked by the retriever for this request;
  * the method, each constraint and the QC rule cite exactly the sources their
    evidence quotes; every quote appears word for word (on word boundaries) in
    the source it names and in the text the scientist sees, and every number in
    that text sits inside such a quote;
  * every argument a step sends to a tool appears in a source that step
    cites, in the form ARG_RULES gives (50 uL per well, A12:H12, tip column 1,
    plate on rail 10); an argument with no rule is refused;
  * the method text names every transfer argument in that same form, so what
    the scientist reads is what runs;
  * the readiness the adapter reported over MCP fits the method (a simulated
    backend with at least 8 channels).

If a check fails it raises PlanError and nothing runs. A real planner (an LLM
agent writing the plan from the same sources) is a proposed part of the larger
architecture, not part of this slice.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

from .retriever import FIXTURES, Source

ENTRY_POINT = "plr_mcp.slice.planner.saved_plan"
LABEL = "SAVED DETERMINISTIC PLAN (no LLM)"
STEP_TOOLS = ("plr_setup_deck", "plr_deck_state", "plr_transfer")


class PlanError(RuntimeError):
    """The saved plan does not fit this request, these sources, or this instrument."""


def _norm(text: str) -> str:
    return " ".join(text.lower().split())


def _tip_phrase(value: Any) -> str:
    """A full tip column, A1:H1 to A12:H12, is written 'tip column N' in the method.
    Any other range (B1:H1, A1:G1) must appear as written, so a partial column
    is never read as a full one."""
    m = re.fullmatch(r"[Aa](\d{1,2}):[Hh](\d{1,2})", str(value))
    return f"tip column {m.group(1)}" if m and m.group(1) == m.group(2) else str(value)


# How each tool argument must be written in a source the step cites.
ARG_RULES: Dict[str, Callable[[Any], str]] = {
    "source": str,
    "dest": str,
    "volume": lambda v: f"{float(v):g} uL per well",
    "tips": _tip_phrase,
    "tip_rail": lambda v: f"tip rack on rail {int(v)}",
    "plate_rail": lambda v: f"plate on rail {int(v)}",
}


def _phrase(name: str, value: Any) -> str:
    try:
        return ARG_RULES[name](value)
    except (TypeError, ValueError):
        raise PlanError(f"argument {name}={value!r} is not a value its source check can read")


def _spans(phrase: str, text: str) -> List[Tuple[int, int]]:
    """Where phrase occurs in text as a whole run of words (rail 1 is not in
    rail 10, and 0 uL is not in 50 uL), after _norm."""
    pattern = r"(?<![a-z0-9])" + re.escape(_norm(phrase)) + r"(?![a-z0-9])"
    return [m.span() for m in re.finditer(pattern, _norm(text))]


def _appears(phrase: str, text: str) -> bool:
    return bool(_norm(phrase)) and bool(_spans(phrase, text))


def _check_text(item: Dict[str, Any], what: str) -> None:
    """Every quote is in the text shown, and every number shown is inside a quote."""
    quotes = [q for qs in item["evidence"].values() for q in qs]
    covered = [span for q in quotes for span in _spans(q, item["text"])]
    for quote in quotes:
        if not _appears(quote, item["text"]):
            raise PlanError(f"the {what} text does not say {quote!r}, which its source says")
    for m in re.finditer(r"[a-z0-9]+(?:[:-][a-z0-9]+)*", _norm(item["text"])):
        if re.search(r"\d", m.group()) and not any(
            a <= m.start() and m.end() <= b for a, b in covered
        ):
            raise PlanError(f"the {what} text says {m.group()!r}, which no quoted source backs")


def _check_arguments(step: Dict[str, Any], picked: Dict[str, Source]) -> None:
    cited = " ".join(picked[sid].text for sid in step["sources"])
    for name, value in step["arguments"].items():
        if name not in ARG_RULES:
            raise PlanError(f"{step['tool']} argument {name!r} has no source check; not proposed")
        if not _appears(_phrase(name, value), cited):
            raise PlanError(
                f"{step['tool']} {name}={value!r} ({_phrase(name, value)!r}) is not in "
                f"{', '.join(step['sources'])}; the saved plan and the source disagree"
            )


def _check_citations(item: Dict[str, Any], picked: Dict[str, Source]) -> None:
    for sid in item["sources"]:
        if sid not in picked:
            raise PlanError(f"the plan cites {sid}, but the retriever did not pick it")
    if "evidence" not in item:
        return
    if sorted(item["evidence"]) != sorted(item["sources"]):
        raise PlanError(
            f"the plan cites {', '.join(item['sources'])}, but its quotes come from "
            f"{', '.join(item['evidence']) or 'no source'}"
        )
    for sid, quotes in item["evidence"].items():
        for quote in quotes:
            if not _appears(quote, picked[sid].text):
                raise PlanError(
                    f"{quote!r} is not in {sid}; the saved plan and the source disagree"
                )


def saved_plan(
    request: str,
    sources: List[Tuple[Source, int]],
    readiness: Dict[str, Any],
    action_id: str,
    fixtures: Path = FIXTURES,
) -> Dict[str, Any]:
    """Return the checked saved plan, with action_id set on its transfer step."""
    plan = json.loads((fixtures / "saved_plan.json").read_text())
    if _norm(request) != _norm(plan["answers_request"]):
        raise PlanError("the saved plan answers only the daily liquid-handling check request")
    if tuple(step["tool"] for step in plan["steps"]) != STEP_TOOLS:
        raise PlanError(f"the saved plan's steps must be {', '.join(STEP_TOOLS)}, in that order")
    picked = {s.id: s for s, _ in sources}
    texts = [("method", plan["method"]), ("QC", plan["qc"])]
    texts += [("constraint", c) for c in plan["constraints"]]
    for what, item in texts:
        if not item.get("evidence"):
            raise PlanError(f"the {what} quotes no source")
        _check_citations(item, picked)
        _check_text(item, what)
    for step in plan["steps"]:
        _check_citations(step, picked)
        _check_arguments(step, picked)
    transfer = plan["steps"][-1]
    for name, value in transfer["arguments"].items():
        if not _appears(_phrase(name, value), plan["method"]["text"]):
            raise PlanError(
                f"the method text does not say {_phrase(name, value)!r}, but plr_transfer "
                f"sends {name}={value!r}"
            )
    if readiness.get("simulated") is not True:
        raise PlanError("this demo runs only on a simulated backend (chatterbox)")
    if (readiness.get("num_channels") or 0) < 8:
        raise PlanError("the method needs 8 channels; the adapter reported fewer")
    for step in plan["steps"]:
        if step.get("takes_action_id"):
            step["arguments"] = {**step["arguments"], "action_id": action_id}
    plan["entry_point"] = ENTRY_POINT
    plan["label"] = LABEL
    plan["deterministic"] = True
    plan["llm"] = False
    return plan
