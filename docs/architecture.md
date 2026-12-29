# Software Factory Architecture

Design for automating repository backlog work (open issues and optional deferred-feature records) so human attention stays focused on architecture and review.

Vocabulary and method credit: **Matt Pocock's `software-factory` skill** (`tasks`, `triggers`, `runs`, `runners`, `services`).

## Problem

Open issues and deferred ideas pile up while triage and small, bounded implementations wait on human time. The goal is to automate planning and routine implementation safely behind explicit human gates and mechanical invariants.

## Services

| Service | Role |
| --- | --- |
| Ticket tracker | GitHub Issues — single source of truth once queued |
| Ticket source | Optional `convert.py` backfill from a deferred-features Markdown file |
| Git host | GitHub |
| Orchestrator | Orca orchestration (default; `herdr` legacy fallback) + optional systemd timer |
| Runner | Local or owned CI/agent worker hosts |
| Observability | Orca lane terminals, JSONL notification log (`~/.cache/factory/notifications.jsonl`), and daily digest |

## Tasks

### 1. Convert (optional one-time backfill)

Converts structured Markdown records into queued GitHub issues:

- `captured`, `candidate`, `validated` → issue labeled `triage:queued`
- `planned` → issue labeled `plan:proposed`
- `rejected`, `duplicate` → skipped

### 2. Triage (`classify`, default cap 5 runs/tick)

- **Trigger:** scheduled tick (or manual dispatch).
- **Does:** builds a deterministic dossier (prior decisions, related branches/docs), drafts a structured JSON plan, runs mechanical lint (with one repair attempt), runs a stronger reviewer pass to fix defects, posts the plan comment, and applies labels. Size `m` plans must carry an ordered, dependency-aware task list.
- **Ends:** `plan:proposed` (size `s`/`m`), `triage:spec` (needs product decisions before implementation), `triage:human` (size `>m` or unclassifiable), or `triage:rejected` (proposal only — never auto-closed; a human confirms by closing).

### 3. Implement (`implement`, default cap 3 runs/tick)

- **Trigger:** `plan:approved` label applied by a human.
- **Does:** claims the issue with `triage:wip`, re-checks the labels after claim to close the TOCTOU revision window, runs the build session in an isolated worktree tests-first, runs a convergence check comparing the branch against the plan, verifies PR body and verification record structure, and opens a real (non-draft) PR.
- **Ends:** clears `triage:wip`, `plan:approved`, `plan:proposed`, and `plan:revise` atomically against fresh labels when converged; parks as `triage:human` on unrecoverable errors.

### 4. Human

- Reads the daily digest, approves or revises plans via label flips (`plan:approved` / `plan:revise`), confirms rejection proposals, and reviews/merges opened PRs.

## Label Control Surface

| Label | Applied by | Meaning |
| --- | --- | --- |
| `triage:queued` | conversion / human | Ready in queue |
| `triage:wip` | tick | Run in flight (claim lock) |
| `size:s` / `size:m` | triage run | Implementable size |
| `plan:proposed` | triage run | Plan comment posted, awaiting review |
| `plan:approved` | human | Approved trigger for implementation |
| `plan:revise` | human | Requests re-plan; blocks build |
| `triage:spec` | triage run | Needs product specification before planning |
| `spec:review` | spec stage | Large spec PR awaiting human approval |
| `spec:approved` | human | Approved trigger for spec implementation |
| `triage:rejected` | triage run | Proposed not-worth-doing; human closes |
| `triage:human` | triage run / tick | Needs decomposition or human judgment |

Every issue state transition goes through `orca_factory.labels.transition()`, backed by `ISSUE_STATE_TRANSITIONS`.

## Concurrency, Idempotence, and Overlap Scheduling

- A cycle lock (`~/.cache/factory/tick.lock`) serializes ticks; per-issue claim locks and live Orca lane/worker checks prevent double runs.
- `overlap_scheduler.py` selects non-overlapping candidates by comparing normalized repository-relative paths extracted from each issue's latest plan comment against in-flight work.
- `worktree_reaper.py` safely cleans up stale worktrees while preserving active lanes.
- On startup, `_recover()` clears orphaned `triage:wip` claims left by dead runs — except when a live Orca lane still owns that issue.

## Formal Verification

The issue lifecycle state machine (`_build_one`, `_park`, `_recover`, `validate_labels`, `check_edge`, `transition`, `ISSUE_STATE_TRANSITIONS`) is modeled in TLA+ at [`formal/model/FactoryIssueLifecycle.tla`](../formal/model/FactoryIssueLifecycle.tla). Mutation scenarios verify that removing any of the three originally discovered race/cleanup fixes breaks the safety or liveness invariants.

## Brakes

- Default slow clock (once-daily systemd timer).
- Hard caps per tick: 5 triage / 3 implement; 2 retries before parking in `triage:human`.
- Real PRs run normal repository CI and human review before merge.
- No unattended merge; every loop terminates at a human gate.
