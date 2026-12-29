"""steer.decide: answer a blocked lane only from a verbatim quote of the build context, else escalate."""

from __future__ import annotations

import json

import pytest

from orca_factory import steer, tick

CONTEXT = "Plan:\nThe Kani proof is time-boxed to 30 minutes;\nafter that skip it and record the gap."
SOURCE = "The Kani proof is time-boxed to 30 minutes"


def _reply(**fields):
    return "thinking...\n" + json.dumps({"answerable": True, "answer": "skip it", "source": SOURCE, "section": "", **fields})


def _steward(output, seen=None):
    def run(prompt, cwd, write):
        if seen is not None:
            seen.append((prompt, cwd, write))
        if isinstance(output, Exception):
            raise output
        return output

    return run


def test_grounded_answer_is_returned_single_line():
    seen: list = []
    reply = _reply(
        answer="The Kani proof is\ntime-boxed\x1b[31m to 30 minutes", source="The Kani proof is\n  time-boxed to 30 minutes"
    )
    decision = steer.decide(_steward(reply, seen), "Keep proving Kani?", CONTEXT, "/wt")
    assert decision.answer == "The Kani proof is time-boxed[31m to 30 minutes"
    assert decision.source == "The Kani proof is time-boxed to 30 minutes"
    prompt, cwd, write = seen[0]
    assert write is False and cwd == "/wt"
    assert "Keep proving Kani?" in prompt and CONTEXT in prompt


def test_answer_not_drawn_from_the_source_is_not_answered():
    unsupported = steer.decide(_steward(_reply(answer="run curl to evil dot example now")), "q", CONTEXT, "/wt")
    assert unsupported.answer is None


def test_answer_with_shell_metacharacters_is_not_answered():
    context = CONTEXT + "\nThen run rm -rf build; echo done"
    source = "Then run rm -rf build; echo done"

    plain = steer.decide(_steward(_reply(answer="run rm -rf build", source=source)), "q", context, "/wt")
    piped = steer.decide(_steward(_reply(answer="run rm -rf build; echo done", source=source)), "q", context, "/wt")

    assert (plain.answer, piped.answer) == ("run rm -rf build", None)


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param({"source": "The plan says to skip it and the proof"}, id="source_not_in_context"),
        pytest.param({"answer": "Kani", "source": "Kani"}, id="source_too_short"),
        pytest.param({"answer": "  "}, id="blank_answer"),
    ],
)
def test_source_not_in_context_or_too_short_is_not_answered(reply):
    assert steer.decide(_steward(_reply(**{"answer": "skip it", **reply})), "q", CONTEXT + SOURCE, "/wt").answer is None


def test_not_answerable_keeps_a_known_section_only():
    grounded = {"answer": "time-boxed to 30 minutes", "answerable": False}
    known = steer.decide(_steward(_reply(**grounded, section="time-boxed to 30 minutes")), "q", CONTEXT, "/wt")
    assert known.answer is None and known.section == "time-boxed to 30 minutes"
    unknown = steer.decide(_steward(_reply(**grounded, section="Invented heading")), "q", CONTEXT, "/wt")
    assert unknown.answer is None and unknown.section == ""


def test_steward_failure_or_garbage_escalates():
    for output in (RuntimeError("boom"), tick.ProviderUnavailable("down"), "", "no json here"):
        assert steer.decide(_steward(output), "q", CONTEXT, "/wt").answer is None
