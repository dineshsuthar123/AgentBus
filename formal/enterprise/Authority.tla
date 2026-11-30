------------------------------- MODULE Authority -------------------------------
EXTENDS Naturals, FiniteSets

CONSTANT Actors, MaxRevision, Fault

VARIABLES policy, lockdown, available, revoked, snapshot, issued, violation

vars == <<policy, lockdown, available, revoked, snapshot, issued, violation>>

NoSnapshot == [policy |-> 0, lockdown |-> 0]
Current == [policy |-> policy.revision, lockdown |-> lockdown.revision]
IdentityActive(actor) == actor \notin revoked
PolicyAllows(actor) == policy.allowed /\ ~lockdown.enabled /\ IdentityActive(actor)
Fresh(actor) == available /\ PolicyAllows(actor) /\ snapshot[actor] = Current

Init ==
    /\ policy = [revision |-> 1, allowed |-> TRUE]
    /\ lockdown = [revision |-> 1, enabled |-> FALSE]
    /\ available = TRUE
    /\ revoked = {}
    /\ snapshot = [actor \in Actors |-> NoSnapshot]
    /\ issued = {}
    /\ violation = FALSE

Publish(allow) ==
    /\ policy.revision < MaxRevision
    /\ policy' = [revision |-> policy.revision + 1, allowed |-> allow]
    /\ UNCHANGED <<lockdown, available, revoked, snapshot, issued, violation>>

SetLockdown ==
    /\ lockdown.revision < MaxRevision
    /\ lockdown' = [revision |-> lockdown.revision + 1, enabled |-> ~lockdown.enabled]
    /\ UNCHANGED <<policy, available, revoked, snapshot, issued, violation>>

Revoke(actor) ==
    /\ actor \notin revoked
    /\ revoked' = revoked \cup {actor}
    /\ UNCHANGED <<policy, lockdown, available, snapshot, issued, violation>>

ToggleAuthority ==
    /\ available' = ~available
    /\ UNCHANGED <<policy, lockdown, revoked, snapshot, issued, violation>>

Evaluate(actor) ==
    /\ available /\ PolicyAllows(actor)
    /\ snapshot[actor] # Current
    /\ snapshot' = [snapshot EXCEPT ![actor] = Current]
    /\ UNCHANGED <<policy, lockdown, available, revoked, issued, violation>>

Admit(actor) ==
    /\ actor \notin issued
    /\ CASE Fault = "cached-allow" ->
              available /\ snapshot[actor] # NoSnapshot
           [] Fault = "offline-allow" ->
              PolicyAllows(actor) /\ snapshot[actor] = Current
           [] Fault = "ignore-lockdown-epoch" ->
              available /\ PolicyAllows(actor) /\ snapshot[actor].policy = policy.revision
           [] OTHER -> Fresh(actor)
    /\ issued' = issued \cup {actor}
    /\ violation' = (violation \/ ~Fresh(actor))
    /\ UNCHANGED <<policy, lockdown, available, revoked, snapshot>>

Next ==
    \/ \E allow \in BOOLEAN : Publish(allow)
    \/ SetLockdown
    \/ ToggleAuthority
    \/ \E actor \in Actors : Revoke(actor) \/ Evaluate(actor) \/ Admit(actor)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ policy \in [revision : 1..MaxRevision, allowed : BOOLEAN]
    /\ lockdown \in [revision : 1..MaxRevision, enabled : BOOLEAN]
    /\ available \in BOOLEAN
    /\ revoked \subseteq Actors
    /\ snapshot \in [Actors -> [policy : 0..MaxRevision, lockdown : 0..MaxRevision]]
    /\ issued \subseteq Actors
    /\ violation \in BOOLEAN

OnlyFreshAuthority == ~violation
=============================================================================
