---- MODULE FactoryIssueLifecycle ----
EXTENDS Naturals

(***************************************************************************)
(* One factory issue: its plan labels (proposed, approved, revise, human), *)
(* the WIP claim, one tick process, a maintainer, and crashes.             *)
(* Assumption: the tick workflow is serialized (one tick at a time), so    *)
(* the snapshot is taken by one process; the claim is optimistic (no CAS). *)
(* Code: src/orca_factory/tick.py (_build_one, _park, _recover),              *)
(* src/orca_factory/labels.py (validate_labels, check_edge, transition).      *)
(***************************************************************************)

CONSTANTS Recheck, Recover, ParkClearsRevise, FinishClearsRevise, HumanDuringBuild, MaxCrashes

Idle == "idle"
Reading == "reading"
Claimed == "claimed"
Building == "building"

VARIABLES proposed, approved, revise, human, wip, pc, built, underRevise, crashes, stranded, aborted

vars == <<proposed, approved, revise, human, wip, pc, built, underRevise, crashes, stranded, aborted>>

\* validate_labels: approval and revision sit on a proposed plan; HUMAN sits on no proposed plan.
ValidLabels == (approved => proposed) /\ (revise => proposed) /\ (human => ~proposed)

PlanOk == approved /\ proposed /\ ~revise

Init ==
    /\ proposed = TRUE /\ approved = TRUE /\ revise = FALSE /\ human = FALSE /\ wip = FALSE
    /\ pc = Idle
    /\ built = 0 /\ underRevise = FALSE /\ crashes = 0 /\ stranded = 0 /\ aborted = FALSE

\* Maintainer edits in the GitHub UI.
HApprove ==
    /\ proposed /\ ~approved /\ ~revise /\ ~human
    /\ approved' = TRUE
    /\ UNCHANGED <<proposed, revise, human, wip, pc, built, underRevise, crashes, stranded, aborted>>

HRevise ==
    /\ proposed /\ ~revise /\ ~human
    /\ (HumanDuringBuild \/ pc # Building)
    /\ revise' = TRUE
    /\ UNCHANGED <<proposed, approved, human, wip, pc, built, underRevise, crashes, stranded, aborted>>

HWithdraw ==
    /\ revise
    /\ revise' = FALSE
    /\ UNCHANGED <<proposed, approved, human, wip, pc, built, underRevise, crashes, stranded, aborted>>

\* Implement stage: pick from the snapshot (not WIP, not REVISE). One tick at a time.
Pick ==
    /\ pc = Idle /\ approved /\ proposed /\ ~revise /\ ~wip
    /\ pc' = Reading
    /\ UNCHANGED <<proposed, approved, revise, human, wip, built, underRevise, crashes, stranded, aborted>>

\* Optimistic claim: adding WIP does not re-check the snapshot.
Claim ==
    /\ pc = Reading
    /\ wip' = TRUE
    /\ pc' = Claimed
    /\ UNCHANGED <<proposed, approved, revise, human, built, underRevise, crashes, stranded, aborted>>

\* Fixed: re-read after the claim; the build starts only while the plan is approved and not under revision.
StartBuild ==
    /\ pc = Claimed
    /\ (~Recheck \/ PlanOk)
    /\ pc' = Building
    /\ built' = built + 1
    /\ underRevise' = (underRevise \/ revise)
    /\ UNCHANGED <<proposed, approved, revise, human, wip, crashes, stranded, aborted>>

\* Re-check failed after the claim: release WIP without building.
AbortBuild ==
    /\ pc = Claimed /\ Recheck /\ ~PlanOk
    /\ wip' = FALSE
    /\ aborted' = TRUE
    /\ pc' = Idle
    /\ UNCHANGED <<proposed, approved, revise, human, built, underRevise, crashes, stranded>>

\* Success: WIP, APPROVED and PROPOSED removed; REVISE too when FinishClearsRevise (the code after the fix: a
\* revision that landed during the build must not outlive its PROPOSED base).
Finish ==
    /\ pc = Building
    /\ wip' = FALSE /\ approved' = FALSE /\ proposed' = FALSE
    /\ revise' = IF FinishClearsRevise THEN FALSE ELSE revise
    /\ pc' = Idle
    /\ UNCHANGED <<human, built, underRevise, crashes, stranded, aborted>>

\* A tick error after the claim: _park (REVISE is removed only when ParkClearsRevise).
Park ==
    /\ pc = Claimed
    /\ wip' = FALSE /\ approved' = FALSE /\ proposed' = FALSE
    /\ revise' = IF ParkClearsRevise THEN FALSE ELSE revise
    /\ human' = TRUE
    /\ pc' = Idle
    /\ UNCHANGED <<built, underRevise, crashes, stranded, aborted>>

Crash ==
    /\ pc \in {Reading, Claimed, Building}
    /\ crashes < MaxCrashes
    /\ pc' = Idle
    /\ crashes' = crashes + 1
    /\ UNCHANGED <<proposed, approved, revise, human, wip, built, underRevise, stranded, aborted>>

\* Next cycle start: _recover clears a WIP left by a dead run (when Recover).
Cycle ==
    /\ pc = Idle
    /\ IF wip
       THEN IF Recover
            THEN (wip' = FALSE /\ stranded' = 0)
            ELSE (wip' = wip /\ stranded' = stranded + 1)
       ELSE (wip' = wip /\ stranded' = 0)
    /\ UNCHANGED <<proposed, approved, revise, human, pc, built, underRevise, crashes, aborted>>

Done == ~proposed
EnvAction == HApprove \/ HRevise \/ HWithdraw
EnvStops == <>[][~EnvAction]_vars

Next ==
    \/ Cycle
    \/ HApprove \/ HRevise \/ HWithdraw
    \/ Pick \/ Claim \/ StartBuild \/ AbortBuild \/ Finish \/ Park \/ Crash
    \/ (Done /\ UNCHANGED vars)

Spec == Init /\ [][Next]_vars /\ WF_vars(Next)
SpecNoFair == Init /\ [][Next]_vars
SpecFiniteEnv == Spec /\ EnvStops
SpecNoFairFiniteEnv == SpecNoFair /\ EnvStops

Termination == <>Done

\* ---- Safety properties ----
NoBuildUnderRevise == ~underRevise
StrandedBounded == stranded <= 1
StateConstraint == stranded <= 2

\* ---- Reachability probes: each is VIOLATED, which proves the state is reachable ----
ProbeRevisedAfterClaim == ~(revise /\ pc = Claimed)
ProbeAborted == ~aborted
ProbeStrandedWip == ~(wip /\ pc = Idle /\ crashes > 0)
====
