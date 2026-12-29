---
name: factory-orchestrate
description: Drive the software factory loop (orca_factory.tick) to drain triage:queued issues — dispatch ticks, pick models, handle locks, stalls, resumes, and report. Use when asked to "run the factory", "drain the queue", or "drive the factory forward".
disable-model-invocation: true
---

# Factory orchestration

You orchestrate the repo's own factory tooling. It owns launching, waiting, nudging, liveness and
escalation. You own the loop around it: dispatch, monitor at tick granularity, unblock, report.
Never reimplement what the tick does; never edit labels or code by hand unless the owner directs it.

## The loop

```bash
set -a; . ~/.config/factory/env; set +a; python3 -m orca_factory.tick --concurrency N --model PROVIDER/MODEL
```

Then count the queue:

```bash
GH_TOKEN="$FACTORY_GH_TOKEN" gh issue list --repo <owner>/<repo> --label triage:queued --state open --json number --jq length
```

Repeat while the count is above 0. One cycle classifies at most 5 (`CLASSIFY_CAP = 5`) and builds at
most 3 approved plans (`IMPLEMENT_CAP = 3`, raise with `--implement-cap`), so expect several rounds.

### Request → command

| Owner asks | Dispatch |
|---|---|
| "build N more approved plans with model M" | `--implement-only --implement-cap N --concurrency N --model M --implement-model M` |
| "keep building until the approved queue is empty" | `--drain --concurrency N` (implies implement-only; rolling pool, refills on FIRST_COMPLETED) |
| "build these specific issues" | `--issues a,b,c --implement-only` |

Knob semantics: `--implement-cap` is the per-cycle build total, `--concurrency` the simultaneous lane
count; the first wave is `min(cap, concurrency)` and finished lanes stay idle until the next tick —
there is no in-cycle refill outside `--drain`.

Model routing: non-spec plans build with `--model`; spec-backed plans build with `--implement-model`
(default `anthropic/claude-sonnet-5-6`). Pass both to force one model on every lane. Never re-derive
this by reading tick.py.


- `env` holds `FACTORY_GH_TOKEN` and `FACTORY_MODEL` (currently `<provider>/<model>`). Never print or echo
  it or any token.
- `--issues` takes ONE comma-separated list: `--issues 12,34`. Never separate args.
- Lock: "another factory tick holds the lock" → wait 2 minutes, retry. Nightly cron owns the lock
  from 02:00 local — hard stop whatever you are doing at 01:50.
- Stall rule: if a round's queued count is unchanged twice in a row, stop and report which issues
  are stuck and why.
- Check-in cadence: never detach a long tick and wait for its exit — a held lane waits indefinitely and a
  question can sit unanswered. Run it under `monitor` and also check in yourself: if no `[plan]`,
  `[lane-ask]`, `[lane-steer]`, `[lane-exit]` or `notify:` line arrives for ~10 minutes, inspect the tick
  log/lanes once and keep the monitor armed (the tooling itself repeats a held/waiting lane's reminder every
  `FACTORY_CHECKIN_S`, default 900 s).

## Running a tick: use `monitor`, react to events

Run the tick under `monitor` (not `bash_background`), so lane events wake you while other lanes keep working:

- Notifications also go to `~/.cache/factory/notifications.jsonl` and Orca mail to `FACTORY_NOTIFY_TO` when
  configured (plus `herdr notification show` fallback). A failed notification prints `[notify-failed] ...`
  to the tick log instead of disappearing; check the durable log if you missed a monitor wake.
- `[lane-ask] ... still waiting (<n>s)` is a periodic reminder for a held lane, not a new question; answer it
  (or re-escalate to the owner) rather than ignoring repeats. A `Factory stall warning` on the first frozen
  check-in is the warning before the second one fails the build closed.

- `[lane-ask] <worktree> <handle>: <why>` — a lane stopped for judgment (including a quiet orphan lane left by a dead tick whose session idled without `FACTORY-BUILD-DONE`; the next tick surfaces it instead of reaping it): an interactive question
  (`ask_user_question`), or the turn ended without `FACTORY-BUILD-DONE` (the text is the model's last
  message). The session stays alive, unbounded: the wait neither closes it nor spends its 2 h build budget
  (`FACTORY_ASK_WAIT_S` can cap it; unset by default). There is no canned "continue" nudge. When the question
  is on record, the line ends `(plan section: <section>)`. Handle it in order:
  1. **Can you answer from what is on record** (the approved plan, the issue, AGENTS.md, ADRs, the code)?
     Answer with `orca-ide terminal send --terminal <handle> --text "<answer>" --enter`. Be specific and cite
     the source; do not guess product behavior.
  2. **If not, escalate to the owner** with `ask_user_question` (lane, the question verbatim, the options you
     see), wait as long as it takes, then relay the owner's answer the same way. Never answer a product or
     scope decision on the owner's behalf; never let the lane time out silently.
  3. A lane that is simply done but missed the marker: send `Print FACTORY-BUILD-DONE`.
- `[lane-steer] <worktree> <handle>: answered '<question>' from '<source>'` — a read-only steward found the
  deciding text verbatim in the build prompt (issue and approved plan) and typed the answer into the pane. It
  asks once per question, answers at most 3 questions per session, and an answered lane emits no `[lane-ask]`
  for that question. If the same question is still blocking on the next poll, or the steward declined or failed,
  the lane escalates as `[lane-ask]` (handle it as above). The idle-without-marker escalation path is unchanged;
  its `[lane-ask]` line and notification text can now carry up to 600 characters.
- Dispatch discipline: after arming the tick, read its `[plan] building N: #a #b ... (cap K, concurrency C)`
  line (or `[plan] drain ...` for `--drain`) and report that issue list — never an assumed lane count.
  A lane can start late without being missing: the gh runner prints `[gh-wait] ...` while it backs off a
  GitHub rate limit (github.py sleeps 15/30/45 s per retry, up to the primary-limit window cap).
- `[lane-exit] #N ok|failed|provider-down: <detail>` — a build lane ended (also emitted when the next tick reaps an orphan lane whose session finished with `FACTORY-BUILD-DONE`; settle it with `--issues N --implement-only`). A built lane reads
  `ok: PR #P met 26/27 (1 unverified)`: `unmet` (the check found a gap) and `unverified` (it could not run
  something) are counted apart; `not assessed` means no usable check result. Failed builds keep their worktree
  for resume; re-run `--issues N --implement-only` after fixing the cause.

Convergence is advisory: a PR with unmet or unverified items is still opened, gets the `hold` label,
posts a comment on the issue naming the unmet criteria, logs `[lane-exit] #N held: ...`, clears the
approved labels, and does NOT get `triage:human`; the PR body carries the table. CI and review are the gates.

The check (`CHECK_PROMPT`): read-only, reviewer model, tools `read,grep,find,ls,bash` (plus an optional
remote check lane tool when `FACTORY_CHECK_LANE_HOSTS` is configured). A build pushes before the check
and again after the fix pass. It skips the
plan's "Maintainer verification after merge" section. A worker build (`FACTORY_WORKERS=1`) has no fix pass: the
gaps stay in the table. A PR that already exists on the branch (a resumed tick) is checked on its pushed head; unmet
or unverified items get the same one bounded fix pass a fresh build gets (in the branch's retained worktree, else a
throwaway one; pushed to the PR), then a re-check, and its body gets the table. Nothing is rebuilt. FIX_PROMPT ends
with FACTORY-BUILD-DONE like the build prompts: without it the pane read a finished fix session as a stall .

Check one PR on its own, any time (no tick lock, no fix pass, no push):
`python3 -m orca_factory.converge <issue> [--write] [--model M] [--thinking T]` prints the table and the counts;
`--write` refreshes the PR body's "## Plan convergence" section. Exit 0 all met, 1 gaps or no result, 2 nothing
to check. Closing a gap is a build: resume the issue.

Resume behavior: a retained branch is rebased onto fresh `origin/main` before the agent starts
(`--autostash`). A conflict does not fail the build: the rebase is aborted and the agent is told to rebase
and resolve it. Custom project-specific build/check instructions can be injected via `FACTORY_EXEC_EXTRA_RULES` and `FACTORY_CHECK_EXTRA_INSTRUCTIONS`.

Lane sessions are closed if the tick dies (SIGTERM handler + atexit). After SIGKILL/crash the next tick reaps them at startup (`[reap] closed orphan session ...`; it holds the lock, so a live lane session has no supervisor). A session with output in the last 5 min is mid-work and is spared (`[reap] spared ...`): its claim stays, so no second session starts in that worktree, and a later tick reaps it once it is quiet. Restarting a tick therefore no longer kills the lanes of the tick it replaces. The old `is_live` guard only looked under `~/.cache/factory/worktrees` and never saw Orca lanes. Never `timeout`-kill a tick to
"probe" it: it claims the issue (`triage:wip`) and launches a real session first.

## Orca workers (FACTORY_WORKERS=1): dispatch and settle

Set `FACTORY_WORKERS=1` (orca backend only; `--drain` is refused). One tick does three things in order:

1. Settle: for each claimed issue with a recorded worker (`~/.cache/factory/dispatches.json`, override with
   `FACTORY_DISPATCH_FILE`), run the build step again. Worker still building -> keep the claim (`report.building`).
   Worker sent `worker_done` succeeded -> commit, rebase, push, open or adopt the PR (`Closes #N`), link it to the
   Orca worktree. Worker failed or killed -> park (`triage:human`).
2. Dispatch: start workers for new approved issues. A worker still building holds one `--implement-cap` slot.
3. Exit. No tick owns a worker, so stopping a tick or the 02:00 lock never kills one. `tries` is 1 in this mode.

Run the tick again to settle: after a `worker_done` wake, after you answer a question, or on the nightly timer.
A tick holds the lock for its whole run, and a `--drain` tick runs for hours. Do not wait for it: `tick --settle`
(FACTORY_WORKERS=1, optional `--issues N`) settles finished workers without the tick lock. It starts nothing, recovers
nothing and reaps nothing, and a per-issue lock stops it settling a build the full tick is settling. A plain tick that
hits `another factory tick holds the lock; exiting` has not touched the worker; the worker is not affected.

Check-in cadence in worker mode: there is no long-lived process watching the workers, so the orchestrator owns the
cadence. Run `tick --settle` (or a full tick) at least every ~10 minutes while any dispatch is live, and immediately
after a `worker_done` wake or after you answer a question. Do not poll or drain your own orchestration mail; let
Orca wake you, then settle. A worker still building for `FACTORY_CHECKIN_S` (default 900 s) without reporting sends
`Factory still building`; an open question reminds every `FACTORY_CHECKIN_S`. If you are away, note that no tick
means no reminder.

Log lines to watch (`monitor`): `[lane-start] #N <dispatch>`, `[lane-ask] <lane> <dispatch>: question|escalation: ...
(id=<msg id>)`, `[lane-exit] #N ok|failed`. `[lane-ask]` prints on every settle tick while the question is open;
the notification/mail reminder repeats only every `FACTORY_CHECKIN_S` (never storms). A failed worker also sends
`Factory needs you` before the build parks.

Answering (orchestrator first, owner second): use the `(id=<msg id>)` from the `[lane-ask]` line —
`orca orchestration reply --id <question msg id> --body "..."` for a `question`;
`orca orchestration send --to dispatch:<id> --subject ... --body ...` for an `escalation`. Both wake a worker that
already ended its turn (measured). Ask the owner when the record does not settle it. A question nobody answers
before `worker_done` goes into the PR body under "Open questions / assumptions"; the answer is still mail.

Measured on pi, 2026-11-07:

- `worker_done` is a message the worker sends: `outcome`, `filesModified`. Read the inbox with `--full`: the concise
  view drops `outcome`, and `payload` is a JSON string. `--full` has no `handled` field: a question is answered by a
  message in its `thread_id`; an escalation by any later message to the dispatch.
- `ask` returns at once and the worker keeps working; the question is durable in the Run inbox.
- A worker that ends its turn alive without `worker_done` raises an `escalation` ("Worker stopped without reporting",
  `stopReason: finished`) in about a minute. It is a question for the orchestrator, not a failure.
- A killed worker sends NO message: only `worker-show` (`state: failed`, `liveness: exited`, `lastError`).
- Mail to the coordinator wakes it at a turn boundary, not mid-turn: always read the inbox, never rely on the wake.
- All builds use one Run (objective `factory builds`, `run-use --id`). `run-use` takes `--id`; `check` takes `--run`.
- Orca's own worker preamble tells the agent to send `worker_done` (the factory prompt adds nothing). The
  FACTORY-BUILD-DONE marker is not read in this mode; a worker that skips `worker_done` raises the escalation.
- `worker-start` warns "could not make it discoverable": Orca UI state, not the launcher. UI not yet inspected.
- A worker that opens its own PR is adopted at settle (title and `Closes #N` body rewritten). No mid-settle fix
  pass: the convergence fix pass is skipped (advisory) because a second worker would start.

## Orca attachment

Lanes start with `orca terminal create --worktree path:<cwd> --title "π - <label>" --command "sh '<script>'"`
(`orca_pane._pi_command` writes the prompt to a temp file and runs `pi` in the worktree, so quoting and
argv size never cut it). `agent launch` is gone: it could fall back to a chat (unsteerable) and has no
`--session` hook. A resumed build continues the worktree's newest pi session with `--session <file>` through
the same launcher; with no saved session it falls back to the full plan prompt. `orca-ide status` may
report `desktopWindowStatus: blocked`; its cause is unverified; do not tell the owner it is a dialog.

## Model selection

- `--model` (or `FACTORY_MODEL`) selects the agent-session model for classification, planning and
  builds. Required. Review defaults to `anthropic/claude-sonnet-5-6` at thinking `xhigh`.
- `orca_factory._agent_runner` handles optional model aliases (`FACTORY_MODEL_ALIASES`) and default effort overrides (`FACTORY_MODEL_EFFORTS`).
- Per-launch selection: Orca refuses `--model` for pi on `agent launch` AND `orchestration worker-start`
  ("Agent pi does not support launch-time model selection"). `orca_pane.pane_runner` therefore writes
  `.pi/settings.json` (defaultProvider/defaultModel/defaultThinkingLevel) into the lane worktree before
  launching `pi`, excludes it from git, and records the lane path in `~/.pi/agent/trust.json` so pi loads
  it (the lane also starts pi with `--approve`). Terminal attached. Do not change Orca's per-agent
  defaults for this.
- Historical trap, keep in mind when reading old logs: builds dispatched before the fix record
  `provider local` in their session JSONL regardless of the tick's `--model`. Verify a lane's model
  from its session log (grep `"provider"`), never from the tick invocation.

## Known failure modes (already fail-closed in the tooling; recognize them in logs)

| Log shape | Meaning |
|---|---|
| `went idle without the FACTORY-BUILD-DONE marker after 2 nudges` | Model answered nothing usable; twice = provider problem, stop burning nudges. BUT check the session log first: a session that did the whole build (PR opened, commits pushed) and only omitted the marker is a FALSE NEGATIVE — the work is on origin, the PR exists, and the tick's triage:human label is noise . |
| `agent produced no commits` | rev-list count 0 vs base. Check whether the branch's work already landed on main another way before assuming the model did nothing. |
| `blocked on an interactive prompt; the build fails closed` | Unattended session hit ask_user; question text is extracted into the error |
| `launched without write tools` | Session cannot edit; launch-level fault, not plan fault |
| Frozen session log after two stall check-ins | Session bricked on one tool call; failed closed by design |

## Direct-push hazard

If a target repository's `AGENTS.md` instructs agents to push directly to `main`, that can conflict
with the factory prompt ("Do not push and do not open a PR; the factory does that"). A direct push
leaves no PR, keeps the issue open (no `Closes #N`), and triggers `agent produced no commits` on
retry. When auditing that failure, check whether the commit already landed on `main` directly
(subject carries `(#N)`). Ensure repository instructions prohibit direct pushes from `factory/issue-*`
branches.

## Issue states and manual unblocks (owner-approved only)

- Lifecycle: `triage:queued` → classify → `plan:proposed` / `plan:approved` / `plan:revise` /
  `spec` / `triage:human` / rejected (with a ground). One state label;
  `plan:proposed` is the base that `approved` and `revise` sit on.
- A failed build leaves `triage:wip` and RETAINS the worktree at
  `$FACTORY_ORCA_ROOT/factory-<N>` (Orca-managed child of the Factory workspace
  at `$FACTORY_ORCA_ROOT/factory`; plain fallback/planning/check worktrees stay
  under `~/.cache/factory/worktrees/`), branch `factory/issue-<N>`. The tick's
  resume path reuses it and continues the worktree's newest pi thread when a session log exists (short
  continue prompt: context and plan are already in the thread); with no saved thread it falls back to the
  full plan prompt with a `RESUMED BUILD` preamble. Just re-run the tick; do not clean up by hand. Check
  the retained worktree for known-red tests the resume must fix first.
- To resume a parked issue: remove `triage:human`, ensure `plan:approved`, then tick (or fold into
  the normal loop). Size/deferred labels are informational.

## Lanes and sequencing

- Independent issues build in parallel lanes up to `--concurrency` (per-stage slot count). Issues
  that edit the same files or share a worktree are the tick's problem — it orders them; yours is
  only not to force conflicting `--issues` sets into one cycle.
- After the queue drains (or a cycle stalls): open PRs for any repair branches awaiting review and
  inspect open PR check statuses (e.g. `gh pr list`).
- Chat surface is banned for factory lanes: chats cannot be steered by other sessions
  (`terminal wait/show/send` fail with `terminal_handle_stale`). Lanes launch through
  `terminal create` (see Orca attachment) and fail closed without a handle; do not reintroduce
  `agent launch`.

## Report at the end

Rounds run; issues classified; plan:proposed / triage:human outcomes; builds landed (PR numbers);
resumes attempted; anything needing the owner (escalations, provider faults, label decisions).
