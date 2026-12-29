"""The S/L rule the spec stage applies to a generated spec.md: mechanical, so the model's opinion never decides it."""

import pytest

from orca_factory import spec_size

BASE = """# Feature Specification: Thing

## User Scenarios & Testing (mandatory)

### User Story 1 - One thing (Priority: P1)

Given a, When b, Then c.

## Requirements (mandatory)

### Functional Requirements

- **FR-001**: System MUST do the thing.

### Authority & Verification (mandatory for behavior or contract changes)

- Domain owner: `app/services/foo.py:Foo`
- Adapter/client consumer: unsupported reason - maintainer tooling only

## Success Criteria (mandatory)

- **SC-001**: It works.
"""


def _stories(n: int) -> str:
    extra = "".join(
        f"\n### User Story {i} - More (Priority: P2)\n\nGiven a, When b, Then c.\n" for i in range(2, n + 1)
    )
    return BASE.replace("\n## Requirements", extra + "\n## Requirements", 1)


def test_a_one_story_spec_without_data_or_ui_is_small():
    result = spec_size.assess(BASE)
    assert result.size == "s" and result.reasons == [] and not result.pause


def test_two_stories_are_still_small_and_three_are_large():
    assert spec_size.assess(_stories(2)).size == "s"
    large = spec_size.assess(_stories(3))
    assert (large.size, large.reasons) == ("l", ["3 user stories (small allows 2)"])


def test_a_key_entity_makes_it_large():
    text = BASE + "\n## Key Entities (include if feature involves data)\n\n- **Widget**: a thing that is stored.\n"
    result = spec_size.assess(text)
    assert (result.size, result.reasons) == ("l", ["new data: key entities Widget"])


def test_an_empty_key_entities_section_does_not():
    assert spec_size.assess(BASE + "\n## Key Entities (include if feature involves data)\n\nNone.\n").size == "s"


def test_ui_and_backend_in_the_authority_section_makes_it_large():
    text = BASE.replace(
        "unsupported reason - maintainer tooling only", "the UI settings view reads the new backend route"
    )
    result = spec_size.assess(text)
    assert (result.size, result.reasons) == ("l", ["UI and backend both change (Authority & Verification names both)"])


def test_a_ui_view_model_consuming_a_repository_adapter_is_not_missed_as_small():
    """The false-small direction: template Authority phrasing naming both sides must not slip past as s."""
    text = BASE.replace(
        "unsupported reason - maintainer tooling only", "the settings view component consumes the repository adapter"
    )
    result = spec_size.assess(text)
    assert (result.size, result.reasons) == ("l", ["UI and backend both change (Authority & Verification names both)"])


def test_backend_only_stays_small():
    text = BASE.replace("unsupported reason - maintainer tooling only", "the operator route calls the service")
    assert spec_size.assess(text).size == "s"


def test_many_requirements_make_it_large():
    text = BASE.replace(
        "- **FR-001**: System MUST do the thing.",
        "\n".join(f"- **FR-{i:03d}**: System MUST do thing {i}." for i in range(1, 14)),
    )
    result = spec_size.assess(text)
    assert (result.size, result.reasons) == ("l", ["13 functional requirements (small allows 12)"])


@pytest.mark.parametrize(("marks", "pause"), [(0, False), (3, False), (4, True)])
def test_more_than_three_unresolved_clarifications_pauses_even_a_small_spec(marks, pause):
    text = BASE + "\n".join(f"\n- FR-9{i}: X [NEEDS CLARIFICATION: q{i}]" for i in range(marks))
    result = spec_size.assess(text)
    assert result.clarifications == marks and result.pause is pause
    assert result.size == "s"


def test_heading_levels_and_dashes_do_not_matter():
    text = BASE.replace("### User Story 1 - One thing", "## User Story 1 \u2014 One thing")
    assert spec_size.assess(_stories(3).replace("### User Story 2 -", "#### User Story 2 \u2014")).size == "l"
    assert spec_size.assess(text).size == "s"
