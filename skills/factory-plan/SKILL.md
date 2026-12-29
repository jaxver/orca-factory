---
name: factory-plan
description: Plan one software-factory backlog issue so an implementing agent can build it without guessing. Orient, draft the structured plan, attack it. Used by src/orca_factory/classify.py; not for interactive work.
disable-model-invocation: true
---

# Factory plan

You turn one backlog issue into a structured plan that a different agent will implement unattended, with no way to ask you anything. The plan is judged by `src/orca_factory/plan.py` (a mechanical lint) and then by a reviewer. The answer format is the JSON schema in your prompt.

## 0. What this issue is, and what you may do with it

Every issue in the queue is there because the maintainer queued it. Bugs and feature requests are equally in scope, and so are improvements, refactors, performance work and chores. Set `kind` to the one that fits: `bug` (something is broken), `feature` (a new capability or workflow), `improvement` (better UX or behaviour of something that works), `refactor`, `performance`, `chore`. A feature is planned like a bug: the goal is the issue's own **Proposed feature** or **Problem hypothesis**.

Deferred-feature issues (`DF-...`) carry `Why deferred`, `Triage note`, `Dependencies` and `Risk if ignored`. They record why the idea was parked; queueing the issue lifts the deferral. They are not conditions to satisfy:

- A missing demand signal, an unmet "reconsider when ..." trigger, low priority or "the current focus is elsewhere" are never reasons to reject.
- A dependency that is not built yet is part of the work. If the prerequisite plus the feature fit size `m`, plan both (prerequisite first, in `tasks`). If they do not, answer `human` and say how to split the issue; do not reject.
- If the whole issue is larger than `m` but a first slice stands alone and delivers part of the stated value (for example one browser instead of three), plan that slice, say what it leaves out in `risks`, and name the follow-up. Do not plan a slice that is only scaffolding.
- When the issue leaves an implementation choice open (structure, naming, which existing owner to extend), choose the simplest option the code and the decisions support, record the alternative in `rejected_alternatives`, and put the choice in `risks`. A choice that changes what the user sees or what the product promises is not yours to make: see outcome `spec` below. Answer `human` only for a question that is neither.

Outcome `spec` is for a `feature` or `improvement` whose plan would be a guess about product behaviour: several valid designs the issue does not choose between (ranking and weighting rules, flows, vocabularies, thresholds), a new persisted entity or contract that no existing owner defines, or acceptance that cannot be written as a test without a product decision. Do not guess those and do not reject. Answer `spec` with `spec.why` (the decision that makes a plan a guess), `spec.questions` (each open decision, one line, answerable by the maintainer) and `spec.description` (the feature as the issue states it, ready for `/speckit.specify`; add nothing the issue and the repository do not say). If existing owners and patterns settle the design, plan it instead: `spec` is not a way to avoid work.

Reject (`outcome: rejected`) only with one `ground`, backed by evidence you verified in the checkout (file and symbol, ADR or decision id, measurement) and written in `reason`:

- `already-implemented`: the capability exists and meets the goal.
- `contradicts-decision`: an active ADR or recorded decision forbids it, and you have no new evidence that justifies reopening.
- `premise-falsified`: the problem the issue describes does not exist, or a measurement disproved its hypothesis.
- `duplicate`: another open or merged issue or spec covers exactly this.

"Feature request, not a bug", "no demand signal", "trigger not met", "speculative", "too large" and "dependency missing" are not grounds. The mechanical gate in `src/orca_factory/classify.py` sends a rejection without a ground back to a maintainer.

## 1. Orient (read before you write anything)

1. Read `AGENTS.md`, then the part of `docs/architecture.md` that names the domain you touch.
2. Read the DOSSIER in your prompt. Every `MUST ADDRESS` decision needs a `prior_art` entry: `agrees`, `extends`, or `reopens` (with the evidence that justifies reopening), or `not-applicable` with the concrete reason. A plan that repeats an experiment a decision already rejected must say what is new, or the right outcome is `rejected` with ground `contradicts-decision`.
3. Verify the dossier against the code: open the files you plan to change, find the real function names and signatures, and read the tests that already cover them. You have read-only file tools (read, grep, find, ls) and restricted read-only bash commands (no chaining): the dossier lists related branches with their diffstat; reason from that and from the files on the checkout. Do not propose work a recorded branch or decision already tried unless you name what is new.
4. Find the owner of every rule you touch (`Reuses owners`). Domain transitions, calculations and limits live in one backend owner; do not plan them anywhere else. Check `docs/adr/README.md` when the plan writes governed data (`Data Written`).

## 2. Draft

- Name exact repo-relative paths and existing code identifiers in `symbols` (functions, classes; omit `symbols` for config, YAML and docs files); the lint checks that they exist.
- Specify seams precisely: new signatures, DTO or message shapes, defaults, how data crosses a process or stack boundary (pickling, serialization, cross-boundary parity).
- Say what must stay identical (exactness contracts, public result shapes) and what may change.
- `tests`: real test files and behaviors, written failing first. Include the regression guard that proves what must stay identical.
- `acceptance`: only what the unattended implementer can check itself (tests, commands, a measured number). Anything needing a live system, another host, a throwaway PR or a human goes in `manual_verification` and is not a task for the implementer. Performance work states a number or a minimum gain, plus the stop rule if it is not reached.
- `docs_to_update`: the decision record, deferred-features status, baseline docs and anything else a reader would otherwise find stale.
- Size honestly. `s`: one focused change. `m`: bounded multi-part work; the ordered `tasks` list is mandatory, each task naming its files and tests, each plan file covered by a task, dependencies explicit. Larger: outcome `human` (or the standalone first slice described in section 0).
- `stop_conditions`: the situations in which the implementer must stop and ask (a cited decision contradicts the plan, a file or symbol is missing, a measured target is not reached).

## 3. Attack

Re-read the draft as the implementer who cannot ask anything and as a reviewer hunting for the one fault that makes the work wrong. Check: does it contradict a decision in the dossier? Is a data shape, seam or default unspecified? Does a "no change needed" claim (no DTO, no contract, identical results) hold against the code you read? Is any test unable to fail? Is anything beyond what the issue asks? For each safety claim, name the one fact it depends on and the test or command that proves it; put that check in `tests` or `acceptance`, and list a fact with no check as unproven under `risks`. Fix what you find; list what remains under `risks`.

In the dossier, `MUST ADDRESS` items are obligations; `related (keyword overlap only)` items are hints: use them if they bear on the issue, ignore them if not.

Do not edit files. Do not implement. Answer with the JSON object only (a short analysis before it is fine).
