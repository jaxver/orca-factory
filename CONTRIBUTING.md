# Contributing

## Setup

Requires Python 3.11 or later and Git.

```sh
python -m venv .venv
. .venv/bin/activate
pip install -e ".[test]" ruff
```

## Checks

Run the test suite, linter, formal model layout check, and REUSE check before
opening a pull request:

```sh
pytest -q
ruff check src tests
python3 formal/check.py --check-layout
uvx reuse lint
```

## Pull Requests

- Keep changes focused and include isolated unit tests (under `tmp_path`, with
  no live `gh` or `orca` calls) for bug fixes and new behavior.
- If modifying `src/orca_factory/labels.py` or lifecycle logic in
  `src/orca_factory/tick.py`, review `formal/model/FactoryIssueLifecycle.tla`
  and run `formal/check.py` (with TLC if installed) plus
  `tests/test_state_machine_factory_lifecycle.py`.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for commit
  messages (`feat: ...`, `fix: ...`, `chore: ...`).
- Never commit tokens, private repository names, or absolute user paths.
