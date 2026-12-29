# Software factory runbook

Daily backlog automation: classify queued issues (cap 5), implement approved plans as real PRs (cap 3), and send one digest.
See [`../docs/architecture.md`](../docs/architecture.md) for the design overview.

## Prerequisites

- `gh` CLI; bot token in `FACTORY_GH_TOKEN` (environment or `.env.credentials`; never commit or print).
- Orca CLI (`orca` / `orca-ide`); optional `herdr` for desktop notification fallback and the legacy pane backend.
- Notification target for the orchestrator: `FACTORY_NOTIFY_TO` in `~/.config/factory/env` (`term_...`, `run:...`, `dispatch:...`, or `bot:...`). Without it, notifications still write to stderr and the durable JSONL log.
- Model for agent sessions: `FACTORY_MODEL` (`provider/model`) in `~/.config/factory/env`.
- Reviewer model that fixes plans and checks builds: `FACTORY_REVIEW_MODEL` and `FACTORY_REVIEW_THINKING`; planner thinking level: `FACTORY_THINKING`.
- Spec-backed build model: `FACTORY_IMPLEMENT_MODEL`; plain plans use `FACTORY_MODEL`.
- Label sync: run `ops/sync-labels.sh` once (and again when label definitions change).

## Configuration (environment variables)

| Variable | Default | Purpose |
| --- | --- | --- |
| `FACTORY_GH_TOKEN` | (required) | GitHub token for issue/PR operations |
| `FACTORY_MODEL` | (required unless `--dry-run`) | Default `provider/model` for classify & implement |
| `FACTORY_IMPLEMENT_MODEL` | `anthropic/claude-sonnet-5-6` | Model for spec-backed builds |
| `FACTORY_REVIEW_MODEL` | `anthropic/claude-sonnet-5-6` | Model for plan review and convergence checks |
| `FACTORY_ORCHESTRATOR` | `orca` | Backend: `orca` or `herdr` |
| `FACTORY_ORCA_ROOT` | `~/orca/workspaces` | Root directory for Orca lane worktrees |
| `FACTORY_ORCA_REPO` | `""` | Orca repository selector (e.g. `name:my-repo`) |
| `FACTORY_WORKTREE_ROOT` | `~/.cache/factory/worktrees` | Plain planning/check worktree directory |
| `FACTORY_TRAIL_ROOT` | `~/.cache/factory/trails` | Decision trail directory |
| `FACTORY_PYTHON_VENV` | `.venv` | Relative path to repository Python venv |
| `FACTORY_SHARED_PREFIXES` | `src/models/,src/api/` | Comma-separated prefixes triggering contract checks |
| `FACTORY_CHECK_LANE_HOSTS` | `""` | Optional remote check lane host allowlist |
| `FACTORY_CHECK_EXTRA_INSTRUCTIONS` | `""` | Extra prompt lines appended to `CHECK_PROMPT` |
| `FACTORY_EXEC_EXTRA_RULES` | `""` | Extra prompt lines appended to build prompts |
| `FACTORY_RUN_PI` | `""` | Path to `run_pi.py` script or runner executable (required for headless agent calls) |
| `FACTORY_PLAN_RULES_CMD` | `""` | Optional command invoked on `plan.md` during spec checks (timeout 60 s) |
| `FACTORY_REGEN_CMD` | `""` | Optional command invoked on shared-prefix changes during pre-push sync |
| `FACTORY_REPAIR_WORKFLOW` | `pr-review-loop.yml` | GitHub Actions workflow checked by `repair_in_progress` |
| `FACTORY_ANTHROPIC_EXTENSION` | `""` | Optional path to Anthropic auth extension for `pi` |
| `FACTORY_AGENT_TOOLS_EXTENSION` | `""` | Optional path to checker lane tools extension for `pi` |
| `FACTORY_PUSH_GATE_CMD` | `""` | Custom push-gate command (`{base}` substituted); defaults to `ruff check` on changed `.py` files |
| `FACTORY_DISTRESS_SPOOL` | `~/.local/state/orca-factory/distress` | Spool directory for agent distress reports |
| `FACTORY_CHECKIN_SPOOL` / `FACTORY_CHECKIN_S` | `900` | Reminder interval (seconds) for held/waiting lanes |

## Install systemd user timer

Edit `WorkingDirectory` and `ExecStart` in `ops/factory-daily.service` to match your checkout, then:

```bash
cp ops/factory-daily.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now factory-daily.timer
```

Re-copy the unit and run `systemctl --user daemon-reload` after any change.

## Operate

- Dry run: `python3 -m orca_factory.tick --dry-run`
- One-time deferred-features conversion: `python3 -m orca_factory.convert --dry-run`, then without `--dry-run`.
- Approve a plan: add the `plan:approved` label (plan comment must exist). Cancel: remove it before the next tick.
- Request changes to a plan: comment what to change and add `plan:revise`; the next tick re-plans and clears approval.
- Reject: close an issue wearing `triage:rejected`.
- Only one tick runs at a time (`~/.cache/factory/tick.lock`); crashed ticks' `triage:wip` claims are released by the next tick unless a live Orca agent session owns the lane.
- In worker mode (`FACTORY_WORKERS=1`), run `python3 -m orca_factory.tick --settle` after a worker finishes or asks, and periodically during active builds.

## Watching and escalating

Run the tick with live log output rather than detaching blindly. Watch for `[plan]`, `[lane-start]`, `[lane-ask]`, `[lane-steer]`, `[lane-exit]`, `[reap]`, and `notify:`.

- `[lane-ask] <worktree> <handle>: <why>` means a lane stopped for judgment: answer from the record with `orca-ide terminal send --terminal <handle> --text "<answer>" --enter`, or escalate to a human maintainer.
- Reminders repeat every `FACTORY_CHECKIN_S` (default 900 s) while held/waiting.
- `orchestrator_notify` writes to stderr, appends JSON lines to `~/.cache/factory/notifications.jsonl` (override with `FACTORY_NOTIFY_LOG`), and sends Orca orchestration mail to `FACTORY_NOTIFY_TO` (fallback: `herdr notification show` when installed).
