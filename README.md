# orca-factory

[![CI](https://github.com/jaxver/orca-factory/actions/workflows/ci.yml/badge.svg)](https://github.com/jaxver/orca-factory/actions/workflows/ci.yml)

Part of [agentic-dev-stack](https://github.com/jaxver/agentic-dev-stack).

Label-driven software factory orchestrator for GitHub Issues and Orca agent lanes — pure Python 3.11+ standard library, with a **TLA+ formally verified issue lifecycle**.

Automates backlog triage (`classify`), bounded spec drafting (`spec`), isolated agent builds (`implement`), overlap-aware scheduling, plan-convergence checks, PR body/verification-record composition, and daily digests — keeping humans strictly in charge of architecture, approvals, and merges.

## Architecture

```text
  GitHub Issues (triage:queued)
         │
         ▼
  ┌──────────────┐   dossier + JSON plan + lint + reviewer
  │   classify   │─────────────────────────────────────────┐
  └──────┬───────┘                                         │
         ├──► plan:proposed ──(human flips label)──► plan:approved
         ├──► triage:spec   ──(spec stage)─────────► spec:review ──► spec:approved
         ├──► triage:rejected (proposal only; human closes)
         └──► triage:human    (needs decomposition / judgment)
                                   │
                                   ▼
  ┌──────────────────────────────────────────────────────────┐
  │  implement (Orca lane / herdr fallback, overlap-aware)   │
  │  claim triage:wip ─► post-claim recheck ─► build ─►      │
  │  convergence check ─► push gate ─► open real PR          │
  └──────────────────────────────────────────────────────────┘
         │
         ▼
  Human review & CI merge (never auto-merged)
```

| Slot | Component |
| --- | --- |
| Ticket tracker | GitHub Issues (single source of truth once queued) |
| Orchestrator | Orca terminals/workers (`orca_pane.py`, `orca_workers.py`) + optional `herdr` fallback (`pane.py`) |
| Scheduler | Overlap-aware candidate picker (`overlap_scheduler.py`) + worktree reaper (`worktree_reaper.py`) |
| Verification | Plan-convergence check (`converge.py`), verification records, PR body linter, shift-left oracles (`oracles.py`) |
| Formal model | TLA+ specification & 9 scenarios (`formal/model/FactoryIssueLifecycle.tla`) |
| Observability | JSONL notification log (`~/.cache/factory/notifications.jsonl`), Orca mail, daily digest (`telemetry.py`) |

See [`docs/architecture.md`](docs/architecture.md) for the full design.

## Label State Machine

All issue state mutations pass through a single writer, `orca_factory.labels.transition()`, enforcing `ISSUE_STATE_TRANSITIONS`. Direct `add_labels` / `remove_labels` calls on state labels are forbidden and checked structurally by `tests/test_state_machine_factory_lifecycle.py`.

| Label | Meaning |
| --- | --- |
| `triage:queued` | Waiting for triage |
| `triage:wip` | Active run claim lock (recovered on crash unless an Orca lane is live) |
| `size:s` / `size:m` | Implementable size (`size:m` requires an ordered, dependency-aware `tasks` list) |
| `plan:proposed` | Structured plan posted, awaiting human review |
| `plan:approved` | Human-approved trigger for implementation |
| `plan:revise` | Human revision requested; blocks build until re-planned |
| `triage:spec` | Needs product specification before planning |
| `spec:review` | Large spec PR awaiting human review |
| `spec:approved` | Approved spec trigger |
| `triage:rejected` | Rejection proposal (never auto-closed) |
| `triage:human` | Escalated for decomposition or human judgment |

## Formal Verification (TLA+)

The core issue lifecycle (`_build_one`, `_park`, `_recover`, `validate_labels`, `check_edge`, `transition`, `ISSUE_STATE_TRANSITIONS`) is formally modeled in TLA+ at [`formal/model/FactoryIssueLifecycle.tla`](formal/model/FactoryIssueLifecycle.tla) with 9 TLC/everystate scenarios in [`formal/model/`](formal/model/).

Three real concurrency/cleanup defects were caught by this model before fixing:

1. **`ParkKeepsRevise`** — `_park` previously removed `plan:proposed` while leaving `plan:revise`, creating an invalid `{revise, human}` label set.
2. **`NoRecheck`** — `_build_one` checked `plan:revise` only on the initial snapshot; a revision landing during the `triage:wip` claim window was still built (TOCTOU).
3. **`HumanDuringBuild`** — the success write previously kept `plan:revise` when clearing `plan:proposed`, leaving an orphaned `{revise}` label when a maintainer requested revisions mid-build.

Additional scenarios verify cycle recovery (`NoRecover`), weak fairness / liveness (`FixedNoFair`), and reachability witnesses (`ReachRevisedClaim`, `ReachAborted`, `ReachStrandedWip`).

```sh
python3 formal/check.py --list
python3 formal/check.py --check-layout
python3 formal/check.py   # runs TLC when tlc/tlc2 is on PATH
```

## Overlap-Aware Scheduling

`orca_factory.overlap_scheduler` parses normalized repository-relative paths from each candidate issue's latest plan comment and prevents concurrent lanes from editing overlapping files. Shared boundary prefixes (configured via `FACTORY_SHARED_PREFIXES`, defaulting to `src/models/,src/api/`) trigger contract regeneration awareness during pre-push sync.

## Quickstart

Requires Python 3.11+ and Git (no third-party runtime dependencies).

```sh
git clone https://github.com/jaxver/orca-factory.git
cd orca-factory
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[test]"

# Sync the label vocabulary to your GitHub repo
ops/sync-labels.sh

# Dry-run one cycle (requires FACTORY_GH_TOKEN)
export FACTORY_GH_TOKEN=...
python3 -m orca_factory.tick --dry-run

# Run a live cycle
export FACTORY_MODEL=provider/model
export FACTORY_ORCA_REPO=name:my-repo
python3 -m orca_factory.tick --concurrency 2
```

### Key environment variables

| Variable | Default | Description |
| --- | --- | --- |
| `FACTORY_GH_TOKEN` | (required) | GitHub token for issue/PR operations |
| `FACTORY_MODEL` | (required live) | Agent model (`provider/model`) |
| `FACTORY_ORCA_ROOT` | `~/orca/workspaces` | Root for Orca lane worktrees |
| `FACTORY_ORCA_REPO` | `""` | Orca repository selector (`name:<repo>`) |
| `FACTORY_WORKTREE_ROOT` | `~/.cache/factory/worktrees` | Plain planning/check worktrees |
| `FACTORY_TRAIL_ROOT` | `~/.cache/factory/trails` | Decision trail directory |
| `FACTORY_PYTHON_VENV` | `.venv` | Relative path to repo Python virtualenv |
| `FACTORY_SHARED_PREFIXES` | `src/models/,src/api/` | Comma-separated shared-boundary prefixes |
| `FACTORY_DEFERRED_PATH` | `docs/deferred-features.md` | Optional deferred-features archive file |
| `FACTORY_PUSH_GATE_CMD` | `""` | Custom push-gate command (`{base}` replaced); defaults to `ruff check` |
| `FACTORY_DISTRESS_SPOOL` | `~/.local/state/orca-factory/distress` | Distress report spool directory |
| `FACTORY_CHECK_LANE_HOSTS` | `""` | Optional remote check lane host allowlist |
| `FACTORY_CHECK_EXTRA_INSTRUCTIONS` | `""` | Extra lines appended to convergence check prompt |
| `FACTORY_EXEC_EXTRA_RULES` | `""` | Extra lines appended to build prompts |
| `FACTORY_RUN_PI` | `""` | Path to `run_pi.py` script or runner executable (required for headless agent calls) |
| `FACTORY_PLAN_RULES_CMD` | `""` | Optional command invoked on `plan.md` during spec checks (timeout 60 s) |
| `FACTORY_REGEN_CMD` | `""` | Optional command invoked on shared-prefix changes during pre-push sync |
| `FACTORY_REPAIR_WORKFLOW` | `pr-review-loop.yml` | GitHub Actions workflow checked by `repair_in_progress` |
| `FACTORY_ANTHROPIC_EXTENSION` | `""` | Optional path to Anthropic auth extension for `pi` |
| `FACTORY_AGENT_TOOLS_EXTENSION` | `""` | Optional path to checker lane tools extension for `pi` |

See [`ops/README.md`](ops/README.md) for the full operator runbook and agent skills in [`skills/`](skills/).

## Systemd Timer Setup

Edit `WorkingDirectory` and `ExecStart` in [`ops/factory-daily.service`](ops/factory-daily.service) to match your checkout, then:

```sh
cp ops/factory-daily.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload && systemctl --user enable --now factory-daily.timer
```

## Development

```sh
pytest -q
uvx ruff@0.17.8 check src tests
uvx reuse lint
python3 formal/check.py --check-layout
```

## Credits

Design vocabulary and method (`tasks`, `triggers`, `runs`, `runners`, `services`) adapted from [**Matt Pocock**](https://github.com/mattpocock/skills)'s `software-factory` skill.

## Related

- [agentic-dev-stack](https://github.com/jaxver/agentic-dev-stack)
- [orca-chief-of-staff](https://github.com/jaxver/orca-chief-of-staff)
- [gh-batch-merge](https://github.com/jaxver/gh-batch-merge)
- [agent-guardrails](https://github.com/jaxver/agent-guardrails)
- [pi-agent-ops](https://github.com/jaxver/pi-agent-ops)

## License

MIT — see [`LICENSE`](LICENSE).
