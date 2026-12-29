import re
from pathlib import Path

UNIT = Path(__file__).resolve().parents[1] / "ops" / "factory-daily.service"


def test_unit_puts_the_user_local_bins_on_path():
    """systemd user units start with a minimal PATH; `gh`, `herdr` and `pi` live under ~/.local (the 02:00 tick
    failed every stage with FileNotFoundError: 'gh' and could not even deliver its own failure digest)."""
    match = re.search(r"^Environment=PATH=(.+)$", UNIT.read_text(), re.MULTILINE)
    assert match, "factory-daily.service must set PATH"
    entries = match.group(1).split(":")
    assert "%h/.local/bin" in entries and "%h/.local/node/bin" in entries
    assert "/usr/bin" in entries and "/bin" in entries


def test_unit_runs_in_the_orca_factory_workspace():
    """The old herdr worktree path no longer exists; the live Factory checkout is the Orca workspace."""
    text = UNIT.read_text()
    match = re.search(r"^WorkingDirectory=(.+)$", text, re.MULTILINE)
    assert match, "factory-daily.service must set WorkingDirectory"
    assert match.group(1).startswith("%h/")
    assert ".herdr/worktrees/" not in text
