import json

import pytest

from orca_factory import github


class Recorder:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, args, input_text=None):
        self.calls.append(list(args))
        for key, value in self.responses.items():
            if key in " ".join(args):
                return value
        return ""


def test_list_issues_sorted_oldest_first():
    payload = json.dumps(
        [
            {
                "number": 2,
                "title": "b",
                "body": "",
                "labels": [{"name": "triage:queued"}],
                "createdAt": "2026-01-02T00:00:00Z",
            },
            {
                "number": 1,
                "title": "a",
                "body": "",
                "labels": [{"name": "triage:queued"}],
                "createdAt": "2026-01-01T00:00:00Z",
            },
        ]
    )
    gh = github.GitHub(Recorder({"issue list": payload}))
    assert [i.number for i in gh.list_issues("triage:queued")] == [1, 2]


def test_issues_with_key_lists_every_state_and_matches_the_exact_marker_only():
    payload = json.dumps(
        [
            {"number": 7, "title": "x", "body": "<!-- signal-key: k:1 -->", "labels": [], "createdAt": "2026-01-01T00:00:00Z", "state": "CLOSED"},
            {"number": 9, "title": "y", "body": "<!-- signal-key: k:1:r1 -->", "labels": [{"name": "a"}], "createdAt": "2026-01-02T00:00:00Z", "state": "OPEN"},
            {"number": 10, "title": "z", "body": "<!-- signal-key: k:12 -->", "labels": [], "createdAt": "2026-01-03T00:00:00Z", "state": "OPEN"},
            {"number": 11, "title": "w", "body": "<!-- signal-key: k -->", "labels": [], "createdAt": "2026-01-04T00:00:00Z", "state": "OPEN"},
        ]
    )
    recorder = Recorder({"issue list": payload})
    found = github.GitHub(recorder).issues_with_key("k:1")
    assert [(issue.number, is_open) for issue, is_open in found] == [(7, False), (9, True)]
    args = recorder.calls[0]
    assert "--search" not in args
    assert args[args.index("--state") + 1] == "all"
    assert int(args[args.index("--limit") + 1]) >= 1000


def test_issues_with_key_does_not_match_a_different_key_that_shares_a_prefix():
    payload = json.dumps(
        [
            {"number": 4, "title": "x", "body": "<!-- signal-key: error:3f9a1c:r1 -->", "labels": [], "createdAt": "2026-01-01T00:00:00Z", "state": "OPEN"},
        ]
    )
    gh = github.GitHub(Recorder({"issue list": payload}))
    assert gh.issues_with_key("error:3f9a") == []
    assert [issue.number for issue, _ in gh.issues_with_key("error:3f9a1c:r1")] == [4]
    assert gh.issues_with_key("error:3f9a1c:r2") == []


def test_label_and_comment_commands():
    run = Recorder({"issue view": '{"labels": [{"name": "triage:queued"}]}'})
    gh = github.GitHub(run)
    gh.add_labels(7, "triage:wip", "size:s")
    gh.remove_labels(7, "triage:queued")
    gh.comment(7, "plan")
    assert run.calls == [
        ["issue", "edit", "7", "--add-label", "triage:wip,size:s"],
        ["issue", "view", "7", "--json", "labels"],
        ["issue", "edit", "7", "--remove-label", "triage:queued"],
        ["issue", "comment", "7", "--body", "plan"],
    ]


def test_remove_labels_skips_labels_the_issue_does_not_have():
    """gh fails the whole edit when any --remove-label is absent; _park clears a whole vocabulary (#1107)."""
    payload = '{"labels": [{"name": "plan:approved"}, {"name": "triage:wip"}]}'
    run = Recorder({"issue view": payload})
    github.GitHub(run).remove_labels(1107, "triage:wip", "plan:approved", "triage:spec")
    assert run.calls == [
        ["issue", "view", "1107", "--json", "labels"],
        ["issue", "edit", "1107", "--remove-label", "triage:wip,plan:approved"],
    ]


def test_remove_labels_with_nothing_present_makes_no_edit():
    run = Recorder({"issue view": '{"labels": []}'})
    github.GitHub(run).remove_labels(1107, "triage:spec", "triage:human")
    assert run.calls == [["issue", "view", "1107", "--json", "labels"]]


def test_create_issue_parses_number_from_url():
    gh = github.GitHub(Recorder({"issue create": "https://github.com/o/r/issues/42\n"}))
    assert gh.create_issue("t", "b", ["triage:queued"]) == 42


def test_open_pr_carries_the_automation_label():
    run = Recorder({"pr create": "https://github.com/o/r/pull/9\n"})
    github.GitHub(run).open_pr("factory/issue-3", "t", "b")
    assert run.calls[0][-2:] == ["--label", "automation"]


def test_open_pr_is_never_draft():
    run = Recorder({"pr create": "https://github.com/o/r/pull/9\n"})
    assert github.GitHub(run).open_pr("factory/issue-3", "t", "b") == 9
    assert "--draft" not in run.calls[0]


def test_bot_token_from_env_then_credentials_file(tmp_path):
    assert github.bot_token({"FACTORY_GH_TOKEN": "abc"}, tmp_path / "none") == "abc"
    creds = tmp_path / ".env.credentials"
    creds.write_text("OTHER=1\nFACTORY_GH_TOKEN=fromfile\n")
    assert github.bot_token({}, creds) == "fromfile"


def test_bot_token_falls_back_to_the_service_env_file(tmp_path):
    """Worktrees have no `.env.credentials`; the systemd EnvironmentFile still carries the token."""
    service = tmp_path / "factory-env"
    service.write_text(f"{github.TOKEN_VAR}=fromservice\n")
    assert github.bot_token({}, tmp_path / "none", service) == "fromservice"


def test_credentials_file_outranks_the_service_env_file(tmp_path):
    creds = tmp_path / ".env.credentials"
    creds.write_text(f"{github.TOKEN_VAR}=fromfile\n")
    service = tmp_path / "factory-env"
    service.write_text(f"{github.TOKEN_VAR}=fromservice\n")
    assert github.bot_token({}, creds, service) == "fromfile"


def test_missing_token_fails_closed(tmp_path):
    with pytest.raises(github.MissingTokenError):
        github.bot_token({}, tmp_path / "none", tmp_path / "also-none")


def _pr_payload():
    return json.dumps(
        [
            {"number": 11, "headRefName": "factory/issue-3", "headRefOid": "abc"},
            {"number": 12, "headRefName": "someone/else", "headRefOid": "def"},
        ]
    )


def test_factory_pr_is_failing_when_a_workflow_run_on_its_head_sha_failed():
    runs = json.dumps(
        [
            {"headSha": "abc", "conclusion": "success"},
            {"headSha": "abc", "conclusion": "failure"},
            {"headSha": "old", "conclusion": "failure"},
        ]
    )
    gh = github.GitHub(Recorder({"pr list": _pr_payload(), "run list": runs}))
    assert [(p.number, p.checks_failing) for p in gh.list_factory_prs()] == [(11, True)]


def test_failures_on_other_shas_and_cancelled_runs_do_not_count():
    runs = json.dumps([{"headSha": "old", "conclusion": "failure"}, {"headSha": "abc", "conclusion": "cancelled"}])
    gh = github.GitHub(Recorder({"pr list": _pr_payload(), "run list": runs}))
    assert [p.checks_failing for p in gh.list_factory_prs()] == [False]


def test_pr_queries_never_request_check_rollup():
    run = Recorder({"pr list": _pr_payload(), "run list": "[]"})
    github.GitHub(run).list_factory_prs()
    assert not any("statusCheckRollup" in " ".join(call) for call in run.calls)



def test_secondary_rate_limit_is_retried_with_backoff(monkeypatch):

    sleeps: list[float] = []
    monkeypatch.setattr(github.time, "sleep", lambda s: sleeps.append(s))

    class FakeCompleted:
        def __init__(self, returncode, stderr):
            self.returncode = returncode
            self.stderr = stderr
            self.stdout = ""

    attempts = {"n": 0}

    def fake_run(args, input=None, capture_output=False, text=False, env=None, check=False, timeout=None, cwd=None):
        attempts["n"] += 1
        if attempts["n"] <= 2:
            return FakeCompleted(1, "GraphQL: was submitted too quickly (addComment)")
        return FakeCompleted(0, "")

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    runner = github.subprocess_runner("t")
    assert runner(["issue", "comment", "1", "--body", "x"], None) == ""
    assert attempts["n"] == 3
    assert sleeps == [15.0, 30.0]


def test_non_rate_limit_errors_fail_immediately(monkeypatch):

    sleeps: list[float] = []
    monkeypatch.setattr(github.time, "sleep", lambda s: sleeps.append(s))

    class FakeCompleted:
        returncode = 1
        stderr = "GraphQL: Not Found"
        stdout = ""

    monkeypatch.setattr(github.subprocess, "run", lambda *a, **k: FakeCompleted())
    runner = github.subprocess_runner("t")
    with pytest.raises(github.GhError):
        runner(["issue", "view", "1"], None)
    assert sleeps == []

def test_primary_rate_limit_wipe_sleeps_toward_reset(monkeypatch):

    sleeps: list[float] = []
    monkeypatch.setattr(github.time, "sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr(github.time, "time", lambda: 1000.0)

    class FakeCompleted:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    def fake_run(args, input=None, capture_output=False, text=False, env=None, check=False, timeout=None, cwd=None):
        if args[:2] == ["api", "rate_limit"]:
            return FakeCompleted(stdout=json.dumps({"resources": {"graphql": {"reset": 1300}}}))
        return FakeCompleted(returncode=1, stderr="GraphQL: API rate limit already exceeded for user ID 9.")

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    runner = github.subprocess_runner("t")
    with pytest.raises(github.GhError):
        runner(["issue", "view", "1"], None)
    assert sleeps == [120.0, 120.0, 120.0]


def test_subprocess_runner_pins_cwd_to_repo_root(monkeypatch):
    seen: list[object] = []

    class FakeCompleted:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_run(args, **kwargs):
        seen.append(kwargs.get("cwd"))
        return FakeCompleted()

    monkeypatch.setattr(github.subprocess, "run", fake_run)
    runner = github.subprocess_runner("t")
    assert runner(["issue", "list"], None) == "ok"
    assert seen == [github.REPO_ROOT]


def test_repair_in_progress_uses_factory_repair_workflow_env(monkeypatch):
    run = Recorder({"run list": "[]"})
    gh = github.GitHub(run)
    monkeypatch.delenv("FACTORY_REPAIR_WORKFLOW", raising=False)
    assert gh.repair_in_progress("factory/issue-3") is False
    assert run.calls[-1][run.calls[-1].index("--workflow") + 1] == github.REPAIR_WORKFLOW

    monkeypatch.setenv("FACTORY_REPAIR_WORKFLOW", "custom-repair.yml")
    assert gh.repair_in_progress("factory/issue-3") is False
    assert run.calls[-1][run.calls[-1].index("--workflow") + 1] == "custom-repair.yml"
