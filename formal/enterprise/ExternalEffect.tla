----------------------------- MODULE ExternalEffect -----------------------------
EXTENDS Naturals

CONSTANT Fault

VARIABLES request, grants, sent, remote, observation, cancellationRequested

vars == <<request, grants, sent, remote, observation, cancellationRequested>>

LocalStates == {"new", "prepared", "in-flight", "unknown", "cancelled", "verified", "no-effect"}
RemoteStates == {"absent", "pending", "applied", "no-effect"}

Init ==
    /\ request = "new"
    /\ grants = 0
    /\ sent = 0
    /\ remote = "absent"
    /\ observation = "unseen"
    /\ cancellationRequested = FALSE

Prepare ==
    /\ request = "new"
    /\ request' = "prepared"
    /\ UNCHANGED <<grants, sent, remote, observation, cancellationRequested>>

ConsumeDispatchMarker ==
    /\ request = "prepared"
    /\ IF Fault = "replay" THEN grants < 2 ELSE grants = 0
    /\ request' = "in-flight"
    /\ grants' = grants + 1
    /\ UNCHANGED <<sent, remote, observation, cancellationRequested>>

Send ==
    /\ request = "in-flight"
    /\ sent < grants
    /\ sent' = sent + 1
    /\ remote' = IF remote = "absent" THEN "pending" ELSE remote
    /\ UNCHANGED <<request, grants, observation, cancellationRequested>>

LoseProcessOrResponse ==
    /\ request = "in-flight"
    /\ request' = "unknown"
    /\ UNCHANGED <<grants, sent, remote, observation, cancellationRequested>>

CompleteAtTarget(outcome) ==
    /\ remote = "pending"
    /\ remote' = outcome
    /\ UNCHANGED <<request, grants, sent, observation, cancellationRequested>>

ReadTarget ==
    /\ request \in {"in-flight", "unknown"}
    /\ observation # remote
    /\ observation' = remote
    /\ UNCHANGED <<request, grants, sent, remote, cancellationRequested>>

RecordOutcome(outcome) ==
    /\ request \in {"in-flight", "unknown"}
    /\ CASE outcome = "verified" -> observation = "applied"
         [] OTHER -> observation = "no-effect" \/
                     (Fault = "empty-is-negative" /\ observation \in {"absent", "pending"})
    /\ request' = outcome
    /\ UNCHANGED <<grants, sent, remote, observation, cancellationRequested>>

Cancel ==
    /\ ~cancellationRequested
    /\ request \in {"new", "prepared", "in-flight", "unknown"}
    /\ cancellationRequested' = TRUE
    /\ request' = IF grants = 0 THEN "cancelled" ELSE request
    /\ UNCHANGED <<grants, sent, remote, observation>>

ReplayOnRecovery ==
    /\ Fault = "replay"
    /\ request = "unknown" /\ grants = 1
    /\ request' = "prepared"
    /\ UNCHANGED <<grants, sent, remote, observation, cancellationRequested>>

Next ==
    \/ Prepare \/ ConsumeDispatchMarker \/ Send \/ LoseProcessOrResponse
    \/ ReadTarget \/ Cancel \/ ReplayOnRecovery
    \/ \E outcome \in {"applied", "no-effect"} : CompleteAtTarget(outcome)
    \/ \E outcome \in {"verified", "no-effect"} : RecordOutcome(outcome)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ request \in LocalStates
    /\ grants \in 0..2
    /\ sent \in 0..2
    /\ remote \in RemoteStates
    /\ observation \in RemoteStates \cup {"unseen"}
    /\ cancellationRequested \in BOOLEAN

NoRedispatch == sent <= grants /\ grants <= 1
VerifiedHasEvidence == request = "verified" => observation = "applied" /\ remote = "applied"
NegativeHasEvidence == request = "no-effect" => observation = "no-effect" /\ remote = "no-effect"
CancelBeforeEffect == request = "cancelled" => grants = 0 /\ sent = 0 /\ remote = "absent"
=============================================================================
