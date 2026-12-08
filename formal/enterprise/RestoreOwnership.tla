--------------------------- MODULE RestoreOwnership ----------------------------
EXTENDS Naturals, FiniteSets

CONSTANT Fault
VARIABLE state

Cells == {"source", "restored"}
Operations == {"first", "different"}
Slots == Cells \X Operations
Generation(cell) == IF cell = "source" THEN 1 ELSE 2
Empty == [withheld |-> {}, revoked |-> FALSE]
Ledger == [withheld : SUBSET Operations, revoked : BOOLEAN]

Init ==
    state = [owner |-> "source", writerGeneration |-> 1, copied |-> FALSE,
             ledger |-> [cell \in Cells |-> Empty], retained |-> Empty,
             grants |-> [slot \in Slots |-> "none"], sent |-> {}, delivered |-> {},
             accepted |-> {}, uncertain |-> {}, observed |-> {},
             staleAccepted |-> FALSE, unauthorizedGrant |-> FALSE]

Reserve(cell, operation, acknowledgment) ==
    /\ (cell = state.owner \/ (Fault = "dual-owner" /\ cell = "source" /\ state.owner = "restored"))
    /\ ~state.ledger[cell].revoked
    /\ operation \notin state.ledger[cell].withheld
    /\ Cardinality(state.ledger[cell].withheld) < 2
    /\ state.grants[<<cell, operation>>] = "none"
    /\ state' = [state EXCEPT !.ledger[cell].withheld = @ \cup {operation},
                    !.grants[<<cell, operation>>] = acknowledgment,
                    !.unauthorizedGrant = @ \/ cell # state.owner]

Revoke ==
    /\ state.owner = "source"
    /\ ~state.ledger["source"].revoked
    /\ state' = [state EXCEPT !.ledger["source"].revoked = TRUE]

Quarantine ==
    /\ state.owner = "source"
    /\ state' = [state EXCEPT !.owner = "none", !.retained = state.ledger["source"]]

FenceFormerTargetWriter ==
    /\ state.owner = "none"
    /\ state.writerGeneration = 1
    /\ state' = [state EXCEPT !.writerGeneration = 0]

Restore(copy) ==
    /\ state.owner = "none"
    /\ state.writerGeneration = 0
    /\ ~state.copied
    /\ state' = [state EXCEPT !.copied = TRUE, !.ledger["restored"] = copy]

Activate ==
    /\ state.owner = "none"
    /\ state.writerGeneration = 0
    /\ state.copied
    /\ (state.ledger["restored"] = state.retained \/ Fault = "ignore-review")
    /\ state' = [state EXCEPT !.owner = "restored", !.writerGeneration = 2]

Send(slot) ==
    /\ slot \notin state.sent
    /\ IF Fault = "ignore-acknowledgment"
       THEN state.grants[slot] # "none"
       ELSE state.grants[slot] = "acknowledged"
    /\ state' = [state EXCEPT !.sent = @ \cup {slot}]

Deliver(slot) ==
    /\ slot \in state.sent \ state.delivered
    /\ LET current == Generation(slot[1]) = state.writerGeneration
           duplicate == \E prior \in state.accepted : prior[2] = slot[2]
           accepts == (current \/ Fault = "stale-target") /\ ~duplicate
       IN state' = [state EXCEPT !.delivered = @ \cup {slot},
                        !.accepted = IF accepts THEN @ \cup {slot} ELSE @,
                        !.staleAccepted = @ \/ (accepts /\ ~current)]

LoseResponse(slot) ==
    /\ slot \in state.accepted \ (state.observed \cup state.uncertain)
    /\ state' = [state EXCEPT !.uncertain = @ \cup {slot}]

Observe(slot) ==
    /\ slot \in state.accepted \ state.observed
    /\ state' = [state EXCEPT !.observed = @ \cup {slot}, !.uncertain = @ \ {slot}]

Next ==
    \/ Revoke
    \/ Quarantine
    \/ FenceFormerTargetWriter
    \/ Restore(Empty) \/ Restore(state.retained)
    \/ Activate
    \/ \E cell \in Cells, operation \in Operations, ack \in {"acknowledged", "unknown"}:
         Reserve(cell, operation, ack)
    \/ \E slot \in Slots : Send(slot) \/ Deliver(slot) \/ LoseResponse(slot) \/ Observe(slot)

Spec == Init /\ [][Next]_state

TypeOK ==
    /\ state.owner \in Cells \cup {"none"}
    /\ state.writerGeneration \in {0, 1, 2}
    /\ state.copied \in BOOLEAN
    /\ state.ledger \in [Cells -> Ledger]
    /\ state.retained \in Ledger
    /\ state.grants \in [Slots -> {"none", "acknowledged", "unknown"}]
    /\ state.sent \subseteq Slots
    /\ state.delivered \subseteq state.sent
    /\ state.accepted \subseteq state.delivered
    /\ state.observed \subseteq state.accepted
    /\ state.uncertain \subseteq state.accepted \ state.observed
    /\ state.staleAccepted \in BOOLEAN
    /\ state.unauthorizedGrant \in BOOLEAN

OnlyCurrentOwnerCanGrant == ~state.unauthorizedGrant
KnownCommitBeforeSend == \A slot \in state.sent : state.grants[slot] = "acknowledged"
RecipientRejectsOldGeneration == ~state.staleAccepted
RestoreDoesNotReviveRights ==
    state.owner = "restored" =>
        /\ state.retained.withheld \subseteq state.ledger["restored"].withheld
        /\ (~state.retained.revoked \/ state.ledger["restored"].revoked)
UncertaintyRetainsHold ==
    state.owner = "restored" =>
        \A slot \in state.uncertain : slot[2] \in state.ledger["restored"].withheld
NoDuplicateTargetOperation ==
    \A operation \in Operations :
        Cardinality({slot \in state.accepted : slot[2] = operation}) <= 1
=============================================================================
