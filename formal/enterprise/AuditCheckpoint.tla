---------------------------- MODULE AuditCheckpoint ----------------------------
EXTENDS Naturals

CONSTANT Tenants, EventLimit, Fault

VARIABLES committed, active, archive, hold, pinned, draft, checkpointViolation, pruneViolation

vars == <<committed, active, archive, hold, pinned, draft, checkpointViolation, pruneViolation>>

Sequences == 1..EventLimit
Entry(tenant, sequence) == <<tenant, sequence>>
Entries(tenant, frontier) == {Entry(tenant, n) : n \in 1..frontier}
EmptyHead == [frontier |-> 0, entries |-> {}]
NoDraft == [parent |-> EmptyHead, head |-> EmptyHead]

Init ==
    /\ committed = [tenant \in Tenants |-> 0]
    /\ active = [tenant \in Tenants |-> {}]
    /\ archive = [tenant \in Tenants |-> {}]
    /\ hold = [tenant \in Tenants |-> {}]
    /\ pinned = [tenant \in Tenants |-> EmptyHead]
    /\ draft = [tenant \in Tenants |-> NoDraft]
    /\ checkpointViolation = FALSE
    /\ pruneViolation = FALSE

Commit(tenant) ==
    /\ committed[tenant] < EventLimit
    /\ committed' = [committed EXCEPT ![tenant] = @ + 1]
    /\ active' = IF Fault = "out-of-transaction" THEN active ELSE
          [active EXCEPT ![tenant] = @ \cup {committed[tenant] + 1}]
    /\ UNCHANGED <<archive, hold, pinned, draft, checkpointViolation, pruneViolation>>

CopyToArchive(tenant, event) ==
    /\ event \in active[tenant] \ archive[tenant]
    /\ archive' = [archive EXCEPT ![tenant] = @ \cup {event}]
    /\ UNCHANGED <<committed, active, hold, pinned, draft, checkpointViolation, pruneViolation>>

PlaceHold(tenant, event) ==
    /\ event \in active[tenant] \ hold[tenant]
    /\ hold' = [hold EXCEPT ![tenant] = @ \cup {event}]
    /\ UNCHANGED <<committed, active, archive, pinned, draft, checkpointViolation, pruneViolation>>

ReleaseHold(tenant, event) ==
    /\ event \in hold[tenant]
    /\ hold' = [hold EXCEPT ![tenant] = @ \ {event}]
    /\ UNCHANGED <<committed, active, archive, pinned, draft, checkpointViolation, pruneViolation>>

Prune(tenant, event) ==
    /\ event \in active[tenant] \cap archive[tenant]
    /\ event <= pinned[tenant].frontier
    /\ Fault = "ignore-hold" \/ event \notin hold[tenant]
    /\ active' = [active EXCEPT ![tenant] = @ \ {event}]
    /\ pruneViolation' = (pruneViolation \/ event \in hold[tenant])
    /\ UNCHANGED <<committed, archive, hold, pinned, draft, checkpointViolation>>

Capture(tenant, headTenant) ==
    /\ committed[tenant] > pinned[tenant].frontier
    /\ headTenant = tenant \/ Fault = "ignore-tenant"
    /\ LET available == active[headTenant] \cup archive[headTenant]
           entries == {Entry(headTenant, n) : n \in available \cap (1..committed[tenant])}
           captured == IF Fault = "ignore-entries"
                       THEN entries \ {Entry(headTenant, 1)} ELSE entries
           candidate == [parent |-> pinned[tenant],
                         head |-> [frontier |-> committed[tenant], entries |-> captured]]
       IN /\ draft[tenant] # candidate
          /\ draft' = [draft EXCEPT ![tenant] = candidate]
    /\ UNCHANGED <<committed, active, archive, hold, pinned, checkpointViolation, pruneViolation>>

Comparable(tenant, candidate) ==
    /\ candidate.parent = pinned[tenant]
    /\ candidate.head.frontier > pinned[tenant].frontier
    /\ pinned[tenant].entries \subseteq candidate.head.entries

Complete(tenant, candidate) ==
    /\ candidate.head.frontier <= committed[tenant]
    /\ candidate.head.entries = Entries(tenant, candidate.head.frontier)

AcceptDraft(tenant) ==
    /\ draft[tenant] # NoDraft
    /\ IF Fault = "accept-rollback" THEN draft[tenant].head.frontier < pinned[tenant].frontier ELSE
           IF Fault \in {"ignore-entries", "ignore-tenant"}
           THEN draft[tenant].parent = pinned[tenant] /\
                draft[tenant].head.frontier > pinned[tenant].frontier
           ELSE Comparable(tenant, draft[tenant])
    /\ Fault \in {"ignore-entries", "ignore-tenant"} \/ Complete(tenant, draft[tenant])
    /\ pinned' = [pinned EXCEPT ![tenant] = draft[tenant].head]
    /\ draft' = [draft EXCEPT ![tenant] = NoDraft]
    /\ checkpointViolation' = (checkpointViolation \/ ~Comparable(tenant, draft[tenant]))
    /\ UNCHANGED <<committed, active, archive, hold, pruneViolation>>

PublishViaAnotherWriter(tenant) ==
    /\ committed[tenant] > pinned[tenant].frontier
    /\ pinned' = [pinned EXCEPT ![tenant] =
          [frontier |-> committed[tenant], entries |-> Entries(tenant, committed[tenant])]]
    /\ UNCHANGED <<committed, active, archive, hold, draft, checkpointViolation, pruneViolation>>

Next ==
    \E tenant \in Tenants :
        \/ Commit(tenant) \/ AcceptDraft(tenant) \/ PublishViaAnotherWriter(tenant)
        \/ \E headTenant \in Tenants : Capture(tenant, headTenant)
        \/ \E event \in Sequences :
            CopyToArchive(tenant, event) \/ PlaceHold(tenant, event) \/
            ReleaseHold(tenant, event) \/ Prune(tenant, event)

Spec == Init /\ [][Next]_vars

Heads == [frontier : 0..EventLimit, entries : SUBSET (Tenants \X Sequences)]
TypeOK ==
    /\ committed \in [Tenants -> 0..EventLimit]
    /\ active \in [Tenants -> SUBSET Sequences]
    /\ archive \in [Tenants -> SUBSET Sequences]
    /\ hold \in [Tenants -> SUBSET Sequences]
    /\ pinned \in [Tenants -> Heads]
    /\ draft \in [Tenants -> [parent : Heads, head : Heads]]
    /\ checkpointViolation \in BOOLEAN
    /\ pruneViolation \in BOOLEAN

MandatoryAuditComplete ==
    \A tenant \in Tenants : active[tenant] \cup archive[tenant] = 1..committed[tenant]

CheckpointComplete ==
    \A tenant \in Tenants :
        /\ pinned[tenant].frontier <= committed[tenant]
        /\ pinned[tenant].entries = Entries(tenant, pinned[tenant].frontier)

CheckpointExtendsPredecessor == ~checkpointViolation
LegalHoldBlocksPrune == ~pruneViolation
=============================================================================
