import json
import subprocess

import pytest

from orca_factory import tick

pytestmark = pytest.mark.usefixtures("no_live_reaper")


def _report(**kwargs):
    return tick.CycleReport(**kwargs)


def test_empty_cycle_sends_no_notification():
    assert tick.format_digest(_report()) is None


def test_one_digest_covers_plans_rejections_and_failures():
    report = _report(
        plans=[(1, "Alpha")],
        rejections=[(2, "Beta", "dup of #1")],
        failures=[(3, "Gamma", "retry cap exhausted")],
        stalled=[(4, "Delta")],
        opened=[(5, "Eps", 600)],
    )
    title, body = tick.format_digest(report)
    assert "1" in title
    for needle in ("#1 Alpha", "#2 Beta", "dup of #1", "#3 Gamma", "retry cap exhausted", "#4 Delta", "PR #600"):
        assert needle in body
    assert body.count("Plans awaiting approval") == 1


def test_notify_called_once_per_cycle():
    calls = []
    tick.deliver(_report(plans=[(1, "Alpha"), (2, "Beta")]), lambda title, body: calls.append((title, body)))
    assert len(calls) == 1


def test_session_text_is_extracted_from_pi_event_lines():
    lines = (
        '{"type": "step_start"}\n'
        '{"type": "text", "part": {"text": "hello "}}\n'
        '{"type": "text", "part": {"text": "world"}}\n'
    )
    assert tick.session_text(lines) == "hello \nworld"
    assert tick.session_text("plain text output") == "plain text output"


def test_implement_runner_falls_back_to_headless_when_herdr_is_unavailable(monkeypatch):
    from orca_factory import pane

    def broken(prompt, cwd, write):
        raise pane.HerdrError("workspace 'Factory' not found")

    monkeypatch.setattr(pane, "pane_runner", lambda *a, **k: broken)
    monkeypatch.setattr(tick, "pi_runner", lambda model, *a, **k: lambda prompt, cwd, write: f"headless:{write}")
    assert tick.implement_runner("local/local")("p", "/wt", True) == "headless:True"


def test_orca_implement_runner_gets_a_read_only_steward(monkeypatch):
    from orca_factory import orca_pane, pane
    from orca_factory._agent_runner import READ_ONLY_TOOLS

    built: list[tuple[tuple, dict, object]] = []
    seen: dict[str, dict] = {}

    def fake_pi_runner(model, *args, **kwargs):
        def runner(prompt, cwd, write):
            return "steward"

        built.append((args, kwargs, runner))
        return runner

    def recording_runner(key):
        def factory(*args, **kwargs):
            seen.setdefault(key, kwargs)

            def run(prompt, cwd, write):
                return ""

            return run

        return factory

    monkeypatch.setattr(tick, "pi_runner", fake_pi_runner)
    monkeypatch.setattr(orca_pane, "pane_runner", recording_runner("orca"))
    monkeypatch.setattr(pane, "pane_runner", recording_runner("herdr"))
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    tick.implement_runner("local/local")
    steward = seen["orca"]["steward"]
    assert "bash" not in READ_ONLY_TOOLS.split(",")
    assert any(kwargs.get("tools") == READ_ONLY_TOOLS and runner is steward for _, kwargs, runner in built)
    assert all("session_dir" not in kwargs for _, kwargs, _ in built)
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "herdr")
    tick.implement_runner("local/local")
    assert "steward" not in seen["herdr"]


def test_herdr_notify_failure_is_not_silent(monkeypatch):
    class Failed:
        returncode = 1
        stderr = "no herdr server\n"

    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: Failed())
    with pytest.raises(RuntimeError, match="herdr notification failed"):
        tick.herdr_notify("title", "body")


def test_digest_is_logged_before_delivery_so_a_failing_notifier_cannot_hide_it(capsys):
    def no_herdr(title, body):
        raise RuntimeError("herdr not found")

    with pytest.raises(RuntimeError, match="herdr not found"):
        tick.deliver(_report(failures=[(3, "Gamma", "gh unavailable")]), no_herdr)
    assert "#3 Gamma: gh unavailable" in capsys.readouterr().out


def test_planner_runs_at_max_thinking_and_reviewer_at_xhigh_unless_overridden(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from factory_fakes import FakeGitHub

    from orca_factory import github

    seen = {}

    def fake_runner(model, timeout_seconds=0, thinking=None, tools=None, **_lane):
        seen[model] = thinking
        return lambda prompt, cwd, write: ""

    monkeypatch.setattr(tick, "pi_runner", fake_runner)
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    monkeypatch.delenv("FACTORY_THINKING", raising=False)
    monkeypatch.delenv("FACTORY_REVIEW_THINKING", raising=False)
    lock = ["--lock", str(tmp_path / "lock")]

    assert tick.main(["--model", "local/m", "--review-model", "r/m", *lock]) == 0
    assert seen == {"local/m": "max", "r/m": "xhigh"}

    seen.clear()
    tick.main(["--model", "local/m", "--review-model", "r/m", "--thinking", "high", "--review-thinking", "high", *lock])
    assert seen == {"local/m": "high", "r/m": "high"}


def test_digest_lists_specs_to_write_with_their_open_questions():
    report = tick.CycleReport(specs=[(7, "Rank by similarity", 3)])
    title, body = tick.format_digest(report)
    assert "Specs to write" in body and "#7 Rank by similarity (3 open questions)" in body
    assert "1 spec" in title


def test_main_wires_the_spec_stage_and_builds_spec_plans_with_the_implement_model(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from factory_fakes import FakeGitHub

    from orca_factory import github, implement

    captured, runners = {}, []
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(tick, "implement_runner", lambda model: runners.append(model) or (lambda *a: ""))
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: captured.update(k) or tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    monkeypatch.delenv("FACTORY_IMPLEMENT_MODEL", raising=False)
    built = {}
    monkeypatch.setattr(implement, "implement_item", lambda *a, **k: built.update(k) or 1)
    assert tick.main(["--model", "local/m", "--lock", str(tmp_path / "lock")]) == 0
    captured["implement_fn"](object())
    assert runners == ["local/m", "anthropic/claude-sonnet-5-6"]


def test_main_routes_neon_and_local_default_efforts_and_agy_implement_runner(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from factory_fakes import FakeGitHub

    from orca_factory import github, orca_pane

    seen: list[tuple[str, str | None, str | None]] = []

    def fake_runner(model, timeout_seconds=0, thinking=None, tools=None, **_lane):
        seen.append((model, thinking, tools))
        return lambda prompt, cwd, write: ""

    monkeypatch.setattr(tick, "pi_runner", fake_runner)
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    monkeypatch.delenv("FACTORY_CLASSIFY_THINKING", raising=False)
    monkeypatch.delenv("FACTORY_THINKING", raising=False)
    monkeypatch.delenv("FACTORY_REVIEW_THINKING", raising=False)
    lock = ["--lock", str(tmp_path / "lock")]

    monkeypatch.setenv("FACTORY_MODEL_ALIASES", '{"neon": "agy/gemini-4-neon"}')
    monkeypatch.setenv("FACTORY_MODEL_EFFORTS", '{"agy/gemini-4-neon": "medium", "local/local": "high"}')
    assert tick.main(["--model", "neon", *lock]) == 0
    assert seen[:2] == [("agy/gemini-4-neon", "medium", tick.EXEC_TOOLS), ("agy/gemini-4-neon", "medium", None)]
    assert (tick.REVIEW_MODEL_DEFAULT, "xhigh", tick.EXEC_TOOLS) in seen

    seen.clear()
    assert tick.main(["--model", "local/local", "--review-model", "r/m", *lock]) == 0
    local_thinkings = [t for m, t, _ in seen if m == "local/local"]
    assert local_thinkings == ["high", "high"]

    seen.clear()
    monkeypatch.setattr(
        orca_pane,
        "pane_runner",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("agy should not use orca_pane")),
    )
    tick.implement_runner("agy/gemini-4-neon")
    assert seen == [("agy/gemini-4-neon", "medium", None)]

    seen.clear()
    monkeypatch.setenv(
        "FACTORY_MODEL_ALIASES",
        '{"helium": "agy/gemini-helium", "luna": "codex/gpt-6-luna", "terra": "codex/gpt-6.1-terra"}',
    )
    monkeypatch.setenv(
        "FACTORY_MODEL_EFFORTS",
        '{"agy/gemini-helium": "high", "codex/gpt-6-luna": "low", "codex/gpt-6.1-terra": "high"}',
    )
    tick.checker_runner("helium", thinking="high")
    tick.checker_runner("luna", thinking="low")
    tick.implement_runner("terra")
    assert seen == [
        ("agy/gemini-helium", "high", tick.EXEC_TOOLS),
        ("codex/gpt-6-luna", "low", tick.EXEC_TOOLS),
        ("codex/gpt-6.1-terra", "high", None),
    ]


def test_main_skips_orca_workers_for_direct_harness_models(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from factory_fakes import FakeGitHub

    from orca_factory import github, implement, orca_workers

    seen = {}
    monkeypatch.setenv("FACTORY_WORKERS", "1")
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick, "pi_runner", lambda model, *a, **k: lambda prompt, cwd, write: f"{model}:{write}")
    monkeypatch.setattr(
        orca_workers,
        "IssueBuild",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("direct harness should not launch pi worker")),
    )
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    captured = {}
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: captured.update(k) or tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    monkeypatch.setattr(implement, "implement_item", lambda *a, **k: seen.update(k) or 1)
    assert (
        tick.main(
            [
                "--model",
                "agy/gemini-helium",
                "--implement-model",
                "codex/gpt-6-luna",
                "--review-model",
                "r/sol",
                "--lock",
                str(tmp_path / "lock"),
            ]
        )
        == 0
    )
    captured["implement_fn"](object())
    assert seen["build"] is None


def _completed(returncode=0, stdout='{"ok": true}', stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def test_orchestrator_notify_writes_durable_log_and_sends_orca_mail(monkeypatch, tmp_path, capsys):
    calls: list[list[str]] = []
    monkeypatch.setenv("FACTORY_NOTIFY_TO", "term_orchestrator")
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick, "herdr_notify", lambda *a: pytest.fail("herdr should not be called when mail succeeds"))

    def fake_run(command, **kwargs):
        calls.append(command)
        return _completed()

    monkeypatch.setattr(tick.subprocess, "run", fake_run)
    tick.orchestrator_notify("Factory needs you", "factory-870: Which design?")
    log = tmp_path / "factory" / "notifications.jsonl"
    entry = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["title"] == "Factory needs you" and entry["body"] == "factory-870: Which design?"
    assert "notify: Factory needs you: factory-870: Which design?" in capsys.readouterr().err
    command = calls[0]
    assert command[:3] == [tick.orca_pane.ORCA_CLI, "orchestration", "send"]
    assert command[command.index("--to") + 1] == "term_orchestrator"
    assert command[command.index("--type") + 1] == "escalation"
    assert command[command.index("--subject") + 1] == "Factory needs you"


def test_orchestrator_notify_mail_failure_is_explicit_and_falls_back_to_herdr(monkeypatch, capsys):
    fallback: list[tuple[str, str]] = []
    monkeypatch.setenv("FACTORY_NOTIFY_TO", "term_orchestrator")
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick, "herdr_notify", lambda title, body: fallback.append((title, body)))
    monkeypatch.setattr(tick.shutil, "which", lambda name: "/usr/bin/herdr" if name == "herdr" else None)
    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: _completed(returncode=1, stderr="runtime unreachable"))
    tick.orchestrator_notify("Factory needs you", "question")
    err = capsys.readouterr().err
    assert "[notify-failed] orca mail to term_orchestrator: orca notification failed: runtime unreachable" in err
    assert fallback == [("Factory needs you", "question")]


def test_orchestrator_notify_without_target_uses_herdr_or_reports_no_channel(monkeypatch, capsys):
    fallback: list[tuple[str, str]] = []
    monkeypatch.delenv("FACTORY_NOTIFY_TO", raising=False)
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick.shutil, "which", lambda name: "/usr/bin/herdr" if name == "herdr" else None)
    monkeypatch.setattr(tick, "herdr_notify", lambda title, body: fallback.append((title, body)))
    tick.orchestrator_notify("Factory needs you", "question")
    assert fallback == [("Factory needs you", "question")]
    fallback.clear()
    monkeypatch.setattr(tick.shutil, "which", lambda name: None)
    tick.orchestrator_notify("Factory needs you", "again")
    assert fallback == [] and "no FACTORY_NOTIFY_TO and no herdr" in capsys.readouterr().err


def _notify_with_orca_stdout(monkeypatch, capsys, stdout):
    fallback: list[tuple[str, str]] = []
    monkeypatch.setenv("FACTORY_NOTIFY_TO", "term_orchestrator")
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick, "herdr_notify", lambda title, body: fallback.append((title, body)))
    monkeypatch.setattr(tick.shutil, "which", lambda name: "/usr/bin/herdr" if name == "herdr" else None)
    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: _completed(stdout=stdout))
    tick.orchestrator_notify("Factory needs you", "question")
    return fallback, capsys.readouterr().err


@pytest.mark.parametrize("stdout", ['"ok"', "[]"])
def test_orchestrator_notify_treats_scalar_orca_json_as_delivered(monkeypatch, capsys, stdout):
    fallback, err = _notify_with_orca_stdout(monkeypatch, capsys, stdout)
    assert fallback == []
    assert "[notify-failed]" not in err


@pytest.mark.parametrize("stdout", ['{"error": "boom"}', '{"error": {"message": "boom"}}'])
def test_orchestrator_notify_error_shapes_fall_back_to_herdr(monkeypatch, capsys, stdout):
    fallback, err = _notify_with_orca_stdout(monkeypatch, capsys, stdout)
    assert "[notify-failed] orca mail to term_orchestrator: orca notification failed: boom" in err
    assert fallback == [("Factory needs you", "question")]


def test_orchestrator_notify_herdr_mode_still_raises_on_failure(monkeypatch, capsys):
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "herdr")
    monkeypatch.setattr(tick, "herdr_notify", lambda *a: (_ for _ in ()).throw(RuntimeError("herdr down")))
    with pytest.raises(RuntimeError, match="herdr down"):
        tick.orchestrator_notify("Factory needs you", "question")
    assert "notify: Factory needs you: question" in capsys.readouterr().err
