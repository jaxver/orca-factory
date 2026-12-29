"""Decide whether a lane blocked on a question is already answered by the approved plan or issue."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable

from orca_factory import classify, plan

MAX_AUTO_ANSWERS, MIN_SOURCE_CHARS, MIN_ANSWER_TOKEN_CHARS = 3, 20, 4
ANSWER_METACHARS = frozenset("|&;$`<>\\")
STEER_PROMPT = "A build agent is blocked on a question. Decide whether the context below already answers it.\n\nAnswer only when the issue or the approved plan states the decision. Never answer a product or scope\ndecision, and never guess: if the context does not settle it, say so.\n\nReply with one JSON object and nothing after it:\n{{\"answerable\": true or false, \"answer\": \"<one short line drawn from the source quote, to type to the agent>\", \"source\": \"<verbatim quote from the context that settles it, at least {min_chars} characters>\", \"section\": \"<verbatim heading or phrase of the plan section the question concerns>\"}}\n\nQUESTION:\n{question}\n\nCONTEXT:\n{context}\n"

@dataclass(frozen=True)
class Decision:
    answer: str | None
    source: str = ""
    section: str = ""

def _normalised(text: str) -> str:
    return " ".join(text.split())

def _tokens(text: str) -> set[str]:
    return {t for t in re.split(r"[^0-9a-z]+", text.lower()) if len(t) >= MIN_ANSWER_TOKEN_CHARS}

def decide(steward: Callable[[str, object, bool], str], question: str, context: str, cwd) -> Decision:
    try:
        output = steward(STEER_PROMPT.format(question=question, context=context, min_chars=MIN_SOURCE_CHARS), cwd, False)
    except RuntimeError:
        return Decision(None)
    if (reply := plan.last_json(classify.session_text(output), "answerable")) is None:
        return Decision(None)
    haystack = _normalised(context)
    sec = _normalised(str(reply.get("section") or ""))
    section = sec if sec and sec in haystack else ""
    source = _normalised(str(reply.get("source") or ""))
    answer = _normalised("".join(ch for ch in str(reply.get("answer") or "") if ch.isprintable() or ch.isspace()))
    grounded = reply.get("answerable") is True and answer and len(source) >= MIN_SOURCE_CHARS and source in haystack and _tokens(answer) <= _tokens(source) and not ANSWER_METACHARS & set(answer)
    return Decision(answer, source, section) if grounded else Decision(None, section=section)
