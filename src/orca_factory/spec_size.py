"""S/L rule for a generated spec.md."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_SMALL_STORIES, MAX_SMALL_REQUIREMENTS, MAX_OPEN_CLARIFICATIONS = 2, 12, 3
_STORY = re.compile(r"(?m)^#{2,4}\s*User Story\s+\d+")
_REQUIREMENT = re.compile(r"(?m)^\s*(?:[-*]\s*)?\**FR-\d+")
_CLARIFICATION = re.compile(r"\[NEEDS CLARIFICATION")
_ENTITY = re.compile(r"(?m)^\s*[-*]\s*\*\*([^*]+)\*\*")
_UI = re.compile(r"\b(UI|view|layout|component|screen)\b", re.IGNORECASE)
_BACKEND = re.compile(r"\b(backend|route|endpoint|service|DTO|contract|persist\w*|adapter|repository|model)\b", re.IGNORECASE)


@dataclass(frozen=True)
class SpecSize:
    size: str
    reasons: list[str] = field(default_factory=list)
    clarifications: int = 0
    pause: bool = False


def _section(text: str, heading: str) -> str:
    m = re.search(rf"(?ms)^#{{2,4}}\s*{heading}[^\n]*\n(.*?)(?=^#{{2,4}}\s|\Z)", text)
    return m.group(1) if m else ""


def assess(spec_text: str) -> SpecSize:
    reasons: list[str] = []
    if (stories := len(_STORY.findall(spec_text))) > MAX_SMALL_STORIES:
        reasons.append(f"{stories} user stories (small allows {MAX_SMALL_STORIES})")
    if (reqs := len(_REQUIREMENT.findall(spec_text))) > MAX_SMALL_REQUIREMENTS:
        reasons.append(f"{reqs} functional requirements (small allows {MAX_SMALL_REQUIREMENTS})")
    if entities := [n.strip() for n in _ENTITY.findall(_section(spec_text, "Key Entities"))]:
        reasons.append(f"new data: key entities {', '.join(entities)}")
    authority = _section(spec_text, "Authority & Verification")
    if _UI.search(authority) and _BACKEND.search(authority):
        reasons.append("UI and backend both change (Authority & Verification names both)")
    open_q = len(_CLARIFICATION.findall(spec_text))
    return SpecSize("l" if reasons else "s", reasons, open_q, open_q > MAX_OPEN_CLARIFICATIONS)
