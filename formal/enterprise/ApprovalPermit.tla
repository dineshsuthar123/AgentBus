----------------------------- MODULE ApprovalPermit -----------------------------
EXTENDS Naturals

CONSTANT Fault

VARIABLES reviews, reviewRevision, timer, revision, permit, consumed, exactViolation, unsafeUse

vars == <<reviews, reviewRevision, timer, revision, permit, consumed, exactViolation, unsafeUse>>

ApprovedBinding ==
    [tenant |-> "alpha", actor |-> "workload", resource |-> "invoice/1",
     action |-> "set-status", fingerprint |-> "reviewed-input"]
Inputs ==
    { ApprovedBinding,
      [ApprovedBinding EXCEPT !.tenant = "beta"],
      [ApprovedBinding EXCEPT !.actor = "other-workload"],
      [ApprovedBinding EXCEPT !.resource = "invoice/2"],
      [ApprovedBinding EXCEPT !.action = "delete"],
      [ApprovedBinding EXCEPT !.fingerprint = "different-input"] }

ReviewStages == 1..2
Deadline == 2
NoPermit == [revision |-> 0, approvedAt |-> 0, withdrawn |-> FALSE]
LivePermit == permit.revision = revision /\ ~permit.withdrawn /\ timer < Deadline

Init ==
    /\ reviews = {}
    /\ reviewRevision = 0
    /\ timer = 0
    /\ revision = 1
    /\ permit = NoPermit
    /\ consumed = 0
    /\ exactViolation = FALSE
    /\ unsafeUse = FALSE

Approve(stage) ==
    /\ timer < Deadline
    /\ stage \notin reviews
    /\ stage = 1 \/ (1 \in reviews /\ revision = reviewRevision)
    /\ reviews' = reviews \cup {stage}
    /\ reviewRevision' = IF stage = 1 THEN revision ELSE reviewRevision
    /\ UNCHANGED <<timer, revision, permit, consumed, exactViolation, unsafeUse>>

Issue ==
    /\ reviews = ReviewStages
    /\ permit = NoPermit
    /\ timer < Deadline
    /\ Fault = "stale-reviews" \/ reviewRevision = revision
    /\ permit' = [revision |-> revision, approvedAt |-> reviewRevision, withdrawn |-> FALSE]
    /\ UNCHANGED <<reviews, reviewRevision, timer, revision, consumed, exactViolation, unsafeUse>>

AdvanceRevision ==
    /\ revision = 1
    /\ revision' = 2
    /\ UNCHANGED <<reviews, reviewRevision, timer, permit, consumed, exactViolation, unsafeUse>>

Tick ==
    /\ timer < Deadline
    /\ timer' = timer + 1
    /\ UNCHANGED <<reviews, reviewRevision, revision, permit, consumed, exactViolation, unsafeUse>>

Withdraw ==
    /\ permit # NoPermit /\ ~permit.withdrawn /\ consumed = 0
    /\ permit' = [permit EXCEPT !.withdrawn = TRUE]
    /\ UNCHANGED <<reviews, reviewRevision, timer, revision, consumed, exactViolation, unsafeUse>>

Consume(binding) ==
    /\ permit.revision = revision
    /\ ~permit.withdrawn
    /\ Fault = "ignore-expiry" \/ timer < Deadline
    /\ IF Fault = "weaken-binding"
          THEN binding.tenant = ApprovedBinding.tenant
          ELSE binding = ApprovedBinding
    /\ IF Fault = "reuse" THEN consumed < 2 ELSE consumed = 0
    /\ consumed' = consumed + 1
    /\ exactViolation' = (exactViolation \/ (binding # ApprovedBinding))
    /\ unsafeUse' = (unsafeUse \/ ~LivePermit)
    /\ UNCHANGED <<reviews, reviewRevision, timer, revision, permit>>

Next ==
    \/ \E stage \in ReviewStages : Approve(stage)
    \/ Issue \/ AdvanceRevision \/ Tick \/ Withdraw
    \/ \E binding \in Inputs : Consume(binding)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ reviews \subseteq ReviewStages
    /\ reviewRevision \in 0..2
    /\ timer \in 0..Deadline
    /\ revision \in 1..2
    /\ permit \in [revision : 0..2, approvedAt : 0..2, withdrawn : BOOLEAN]
    /\ consumed \in 0..2
    /\ exactViolation \in BOOLEAN
    /\ unsafeUse \in BOOLEAN

ExactBinding == ~exactViolation
SingleUse == consumed <= 1
RequiredReviews == consumed > 0 => reviews = ReviewStages /\ permit.approvedAt = permit.revision
OnlyLivePermit == ~unsafeUse
=============================================================================
