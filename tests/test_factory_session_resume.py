"""Classify retries resume the issue's Pi thread instead of restarting the triage."""

from factory_fakes import FakeGitHub

from orca_factory import labels, tick


def _saved_thread(tmp_path, monkeypatch, number):
    monkeypatch.setattr(tick, "SESSIONS_ROOT", tmp_path)
    thread = tmp_path / f"classify-{number}"
    thread.mkdir()
    (thread / "s.jsonl").write_text("{}")
    return thread


def test_parking_a_classify_failure_removes_the_saved_thread(tmp_path, monkeypatch, no_live_reaper):
    thread = _saved_thread(tmp_path, monkeypatch, 1)
    gh = FakeGitHub()
    gh.seed(1, "broken", [labels.QUEUED])

    def classify(issue):
        raise RuntimeError("bad verdict")

    tick.run_cycle(gh, classify_fn=classify, implement_fn=None, tries=2)
    assert labels.HUMAN in gh.labels(1)
    assert not thread.exists()


def test_provider_outage_keeps_the_saved_thread(tmp_path, monkeypatch, no_live_reaper):
    thread = _saved_thread(tmp_path, monkeypatch, 1)
    gh = FakeGitHub()
    gh.seed(1, "down", [labels.QUEUED])

    def classify(issue):
        raise tick.ProviderUnavailable("down")

    tick.run_cycle(gh, classify_fn=classify, implement_fn=None, tries=2)
    assert (thread / "s.jsonl").exists()


def test_pi_runner_starts_a_per_issue_session_then_resumes_it(tmp_path, monkeypatch):
    captured = []

    class Result:
        returncode, stdout, stderr = 0, "ok", ""

    monkeypatch.setattr(tick.subprocess, "run", lambda command, **k: (captured.append(command), Result())[1])
    sessions = tmp_path / "classify-1"
    tick.pi_runner("local/model", session_dir=sessions)("first prompt", None, False)
    assert captured[0][captured[0].index("--session-dir") + 1] == str(sessions)
    assert captured[0][captured[0].index("--prompt") + 1] == "first prompt"
    assert "--continue-prompt" not in captured[0]

    (sessions / "session.jsonl").write_text("{}")
    tick.pi_runner("local/model", session_dir=sessions)("nudge", None, False)
    assert captured[1][captured[1].index("--continue-prompt") + 1] == "nudge"
    assert "--prompt" not in captured[1]


def test_resuming_runner_nudges_only_the_first_call_of_a_saved_thread(tmp_path):
    saved = tmp_path / "classify-1"
    saved.mkdir()
    (saved / "session.jsonl").write_text("{}")
    prompts = []
    run = tick.resuming_runner(lambda prompt, cwd, write: prompts.append(prompt) or "ok", saved)
    run("classify prompt", None, False)
    run("repair prompt", None, False)
    assert prompts == [tick.RESUME_NUDGE, "repair prompt"]

    fresh = tmp_path / "classify-2"
    prompts.clear()
    tick.resuming_runner(lambda prompt, cwd, write: prompts.append(prompt) or "ok", fresh)("classify prompt", None, False)
    assert prompts == ["classify prompt"]


def test_implement_runner_thread_resume_uses_the_worktree_session_dir(tmp_path, monkeypatch):
    captured = []

    class Result:
        returncode, stdout, stderr = 0, "ok", ""

    monkeypatch.setattr(tick.subprocess, "run", lambda command, **k: (captured.append(command), Result())[1])
    monkeypatch.setattr(tick.pane, "SESSIONS_ROOT", tmp_path / "sessions")
    sessions = tick.pane.sessions_dir("/wt")
    sessions.mkdir(parents=True)
    runner = tick.pi_runner("local/model", worktree_sessions=True)
    runner("full prompt", "/wt", True, resume_prompt="continue")
    assert captured[0][captured[0].index("--session-dir") + 1] == str(sessions)
    assert captured[0][captured[0].index("--prompt") + 1] == "full prompt"
    assert "--continue-prompt" not in captured[0]

    (sessions / "old.jsonl").write_text("{}")
    runner("full prompt", "/wt", True, resume_prompt="continue")
    assert captured[1][captured[1].index("--continue-prompt") + 1] == "continue"
    assert "--prompt" not in captured[1]

    runner("fix prompt", "/wt", True)
    assert captured[2][captured[2].index("--prompt") + 1] == "fix prompt"
    assert "--continue-prompt" not in captured[2]
