---
name: formal-factory-issue-lifecycle
description: Formal check of one factory issue's plan labels, WIP claim, and build-revision race across tick stages and crashes. A TLA+ model checked by everystate (primary) and TLC (cross-check), with Fixed passing and pre-fix mutations failing. Use before or after changing src/orca_factory/labels.py (ISSUE_STATE_TRANSITIONS, check_edge, transition, validate_labels) or src/orca_factory/tick.py (_build_one, _park, _recover).
disable-model-invocation: true
---

# Formal model: factory issue lifecycle

TLA+ model of one factory issue's plan labels (`proposed`, `approved`, `revise`, `human`), the `triage:wip` claim, `src/orca_factory/tick.py` (`_build_one`, `_park`, `_recover`), and crashes. Verifies the label, claim, and revision-race invariants.

## Findings (fixed)

The writer was split: each stage added and removed labels on its own. Three defects were found by the model and confirmed on the real code before the fix:

1. `_park` left `REVISE` beside a removed `PROPOSED`. The result `{REVISE, HUMAN}` is an invalid set.
2. `_build_one` checked `REVISE` only on the initial snapshot. A revision landing after the `WIP` claim was built anyway (TOCTOU).
3. The success write of `_build_one` removed `WIP`, `APPROVED`, and `PROPOSED` against the snapshot labels and kept `REVISE`. A maintainer revision made during the build left `{REVISE}` without its `PROPOSED` base, an invalid set. The success write now clears `REVISE` too against the post-claim `fresh.labels`.

All three are fixed in `src/orca_factory/tick.py`; the single writer is `src/orca_factory/labels.py::transition` backed by `ISSUE_STATE_TRANSITIONS`.

## Model (`model/FactoryIssueLifecycle.tla`)

| Scenario (`model/*.cfg`) | Expect | Role |
|---|---|---|
| `Fixed` | pass | Re-check after claim, `_park` clears `REVISE`, success write clears `REVISE`, `_recover` clears `WIP` |
| `ParkKeepsRevise` | fail | `_park` does not clear `REVISE` (`ValidLabels`) |
| `NoRecheck` | fail | Build starts without post-claim re-check (`NoBuildUnderRevise`) |
| `NoRecover` | fail | No `_recover` at cycle start (`StrandedBounded`) |
| `HumanDuringBuild` | fail | Success write keeps `REVISE` without `PROPOSED` (`ValidLabels`) |
| `ReachRevisedClaim` | fail | Reachability probe: revision lands during claim window |
| `ReachAborted` | fail | Reachability probe: re-check abort is taken |
| `ReachStrandedWip` | fail | Reachability probe: crash leaves `WIP` without recovery |

## Boundary

- Modelled: label sets (`proposed`, `approved`, `revise`, `human`, `wip`), one tick at a time, one maintainer, crashes at any non-idle step, the next-cycle `_recover`.
- Assumed: one tick works an issue at a time. Concurrent ticks hold a per-issue flock (`orca_workers.claim`) around classify, build, settle and `_recover`, so a tick skips an issue another tick holds; the model sees one tick. The claim is optimistic: GitHub labels have no compare-and-set, so a human edit in the claim window is narrowed (the post-claim re-read) rather than atomic.
- Not modelled: `classify`, `spec`, PR/CI verdicts (`pr_stage`, `tier0`, `repair_admission`), cycle caps, and `REJECTED`/`HUMAN` re-queue by a maintainer (these are covered by `tools/tests/test_state_machine_factory_lifecycle.py`).

## Run

```
python3 .agents/skills/formal-factory-issue-lifecycle/scripts/check.py          # everystate + drift
python3 .agents/skills/formal-factory-issue-lifecycle/scripts/check.py --tlc    # TLC cross-check
python3 .agents/skills/formal-factory-issue-lifecycle/scripts/check.py --drift  # drift only
python3 .agents/skills/formal-factory-issue-lifecycle/scripts/check.py --accept # record COVERAGE.json
```

Exit 0 ok; 1 unexpected verdict; 2 tooling missing; 3 covered code changed. Read any counterexample with the pstack `/statechart` skill to inspect the shortest trace to the violated invariant.
