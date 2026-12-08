------------------------------ MODULE WorkerLease ------------------------------
EXTENDS Naturals

CONSTANT Workers, Fault

VARIABLES now, owner, fence, expires, tickets, effectFence, observed, settled, violation

vars == <<now, owner, fence, expires, tickets, effectFence, observed, settled, violation>>

NoOwner == "unclaimed"
TimeLimit == 4
FenceLimit == 3
LeaseDuration == 2
CurrentTicket(worker) ==
    /\ owner = worker
    /\ tickets[worker] = fence
    /\ fence > 0

CurrentLease(worker) == CurrentTicket(worker) /\ now < expires
MayWrite(worker) ==
    CASE Fault = "ignore-fence" -> tickets[worker] > 0 /\ now < expires
      [] Fault = "ignore-expiry" -> CurrentTicket(worker)
      [] OTHER -> CurrentLease(worker)

Init ==
    /\ now = 0
    /\ owner = NoOwner
    /\ fence = 0
    /\ expires = 0
    /\ tickets = [worker \in Workers |-> 0]
    /\ effectFence = 0
    /\ observed = FALSE
    /\ settled = FALSE
    /\ violation = FALSE

Claim(worker) ==
    /\ ~settled
    /\ now >= expires
    /\ fence < FenceLimit
    /\ owner' = worker
    /\ fence' = fence + 1
    /\ expires' = now + LeaseDuration
    /\ tickets' = [tickets EXCEPT ![worker] = fence + 1]
    /\ UNCHANGED <<now, effectFence, observed, settled, violation>>

Heartbeat(worker) ==
    /\ CurrentLease(worker)
    /\ expires < now + LeaseDuration
    /\ expires' = now + LeaseDuration
    /\ UNCHANGED <<now, owner, fence, tickets, effectFence, observed, settled, violation>>

Tick ==
    /\ now < TimeLimit
    /\ now' = now + 1
    /\ UNCHANGED <<owner, fence, expires, tickets, effectFence, observed, settled, violation>>

BeginEffect(worker) ==
    /\ MayWrite(worker)
    /\ effectFence = 0
    /\ effectFence' = tickets[worker]
    /\ violation' = (violation \/ ~CurrentLease(worker))
    /\ UNCHANGED <<now, owner, fence, expires, tickets, observed, settled>>

ObserveEffect ==
    /\ effectFence > 0 /\ ~observed
    /\ observed' = TRUE
    /\ UNCHANGED <<now, owner, fence, expires, tickets, effectFence, settled, violation>>

Settle(worker) ==
    /\ MayWrite(worker)
    /\ observed /\ ~settled
    /\ settled' = TRUE
    /\ violation' = (violation \/ ~CurrentLease(worker))
    /\ UNCHANGED <<now, owner, fence, expires, tickets, effectFence, observed>>

Next ==
    \/ Tick \/ ObserveEffect
    \/ \E worker \in Workers : Claim(worker) \/ Heartbeat(worker) \/ BeginEffect(worker) \/ Settle(worker)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ now \in 0..TimeLimit
    /\ owner \in Workers \cup {NoOwner}
    /\ fence \in 0..FenceLimit
    /\ expires \in 0..(TimeLimit + LeaseDuration)
    /\ tickets \in [Workers -> 0..FenceLimit]
    /\ effectFence \in 0..FenceLimit
    /\ observed \in BOOLEAN
    /\ settled \in BOOLEAN
    /\ violation \in BOOLEAN

OnlyCurrentLeaseWrites == ~violation
OrderedTickets == \A worker \in Workers : tickets[worker] <= fence
ObservedBeforeSettle == settled => observed /\ effectFence > 0
=============================================================================
