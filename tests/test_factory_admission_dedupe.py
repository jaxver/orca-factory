from factory_fakes import FakeGitHub

from orca_factory import admission, labels


def test_new_suggestion_creates_one_queued_issue_with_origin_footer():
    gh = FakeGitHub()
    result = admission.admit(gh, "Add pit window export", "Export pit windows as CSV.", origin="defer-skill")
    assert result.kind == "created"
    issue = gh.issue(result.issue_number)
    assert gh.labels(issue.number) == {labels.QUEUED}
    assert "origin: defer-skill" in issue.body


def test_matching_open_entry_is_updated_not_duplicated():
    gh = FakeGitHub()
    gh.seed(7, "Add pit window export", [labels.QUEUED])
    result = admission.admit(gh, "Add pit-window export", "Also as JSON.", origin="defer-skill")
    assert result.kind == "merged" and result.issue_number == 7
    assert len(gh.issues) == 1
    assert "Also as JSON." in gh.issue_comments(7)[0]


def test_matching_converted_record_updates_its_issue():
    gh = FakeGitHub()
    gh.seed(9, "Agent task continuation record", [labels.PROPOSED])
    records = [admission.KnownRecord("DF-1", "Agent task continuation record", issue_number=9)]
    result = admission.admit(
        gh, "Agent task continuation record", "More evidence.", origin="defer-skill", records=records
    )
    assert (result.kind, result.issue_number) == ("merged", 9)
    assert len(gh.issues) == 1


def test_matching_unconverted_record_is_skipped_with_reason():
    gh = FakeGitHub()
    records = [admission.KnownRecord("DF-2", "Hosted workspace self-provisioning", issue_number=None)]
    result = admission.admit(gh, "Hosted workspace self provisioning", "x", origin="defer-skill", records=records)
    assert result.kind == "skipped" and "DF-2" in result.reason
    assert not gh.issues

KEY = "error:3f9a1c"
MARK = f"<!-- signal-key: {KEY} -->"


def test_open_key_match_takes_a_comment_and_creates_nothing():
    gh = FakeGitHub()
    gh.seed(7, "Hosted error: customer-services ValueError", [labels.QUEUED], body=f"first\n\n{MARK}")
    result = admission.admit(gh, "Unrelated wording", "second sighting", origin="hosted-error-sweep", key=KEY)
    assert (result.kind, result.issue_number) == ("merged", 7)
    assert len(gh.issues) == 1
    assert "second sighting" in gh.issue_comments(7)[0]


def test_closed_key_match_files_possible_regression_and_never_reopens():
    gh = FakeGitHub()
    gh.seed(7, "Hosted error: customer-services ValueError", [labels.QUEUED], body=MARK, closed=True)
    result = admission.admit(gh, "Hosted error: customer-services ValueError", "again", origin="hosted-error-sweep", key=KEY)
    assert result.kind == "created"
    body = gh.issue(result.issue_number).body
    assert body.startswith("Possible regression of #7")
    assert f"<!-- signal-key: {KEY}:r1 -->" in body
    assert gh.issues[7]["state"] == "CLOSED"
    assert gh.issue_comments(7) == []


def test_open_regression_entry_takes_later_matches():
    gh = FakeGitHub()
    gh.seed(7, "Hosted error", [labels.QUEUED], body=MARK, closed=True)
    gh.seed(8, "Hosted error", [labels.QUEUED], body=f"Possible regression of #7\n\n<!-- signal-key: {KEY}:r1 -->")
    result = admission.admit(gh, "Hosted error", "third sighting", origin="hosted-error-sweep", key=KEY)
    assert (result.kind, result.issue_number) == ("merged", 8)
    assert "third sighting" in gh.issue_comments(8)[0]


def test_second_regression_uses_next_suffix_after_a_closed_first_regression():
    gh = FakeGitHub()
    gh.seed(7, "Hosted error", [labels.QUEUED], body=MARK, closed=True)
    gh.seed(8, "Hosted error", [labels.QUEUED], body=f"Possible regression of #7\n\n<!-- signal-key: {KEY}:r1 -->", closed=True)
    result = admission.admit(gh, "Hosted error", "again", origin="hosted-error-sweep", key=KEY)
    body = gh.issue(result.issue_number).body
    assert result.kind == "created"
    assert body.startswith("Possible regression of #8")
    assert f"<!-- signal-key: {KEY}:r2 -->" in body


def test_new_keyed_entry_writes_marker_and_ignores_title_similarity_when_key_differs():
    gh = FakeGitHub()
    gh.seed(7, "Hosted error: customer-services ValueError", [labels.QUEUED])
    result = admission.admit(gh, "Hosted error: customer-services ValueError", "x", origin="hosted-error-sweep", key="error:other")
    assert result.kind == "created"
    assert "<!-- signal-key: error:other -->" in gh.issue(result.issue_number).body
    assert gh.comments == []


def test_without_key_closed_title_match_is_not_consulted():
    gh = FakeGitHub()
    gh.seed(7, "Add pit window export", [labels.QUEUED], body="Possible regression of #3", closed=True)
    result = admission.admit(gh, "Add pit window export", "again", origin="defer-skill")
    assert result.kind == "created"
    assert "signal-key" not in gh.issue(result.issue_number).body


def test_second_sighting_of_a_fresh_key_merges_into_the_issue_just_created():
    gh = FakeGitHub()
    first = admission.admit(gh, "Hosted error", "one", origin="hosted-error-sweep", key=KEY)
    second = admission.admit(gh, "Hosted error", "two", origin="hosted-error-sweep", key=KEY)
    assert (first.kind, second.kind, second.issue_number) == ("created", "merged", first.issue_number)
    assert len(gh.issues) == 1


def test_key_lookup_in_fake_matches_exact_marker_not_prefix():
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.QUEUED], body="<!-- signal-key: error:3f9a1c -->")
    gh.seed(2, "b", [labels.QUEUED], body="<!-- signal-key: error:3f9a1c:r1 -->")
    gh.seed(3, "c", [labels.QUEUED], body="<!-- signal-key: error:3f9a1c2 -->")
    assert {issue.number for issue, _ in gh.issues_with_key("error:3f9a1c")} == {1, 2}
    assert {issue.number for issue, _ in gh.issues_with_key("error:3f9a1c:r1")} == {2}
    assert gh.issues_with_key("error:3f9a") == []
