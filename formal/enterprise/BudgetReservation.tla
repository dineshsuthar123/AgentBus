--------------------------- MODULE BudgetReservation ---------------------------
EXTENDS Naturals

CONSTANT Fault

VARIABLES period, requestPeriod, phase, quotedPeriod, verdict, charged

vars == <<period, requestPeriod, phase, quotedPeriod, verdict, charged>>

Requests == 1..3
Periods == 1..2
Dimensions == {"tokens", "money"}
Phases == {"new", "held", "in-flight", "unknown", "void", "settled"}
Limit == [tokens |-> 3, money |-> 3]
Zero == [tokens |-> 0, money |-> 0]

Bound(request) ==
    CASE request = 1 -> [tokens |-> 2, money |-> 1]
      [] request = 2 -> [tokens |-> 1, money |-> 2]
      [] OTHER -> [tokens |-> 2, money |-> 2]

Actual(request) == [Bound(request) EXCEPT !.tokens = 1]

ActiveHold(request) == phase[request] \in {"held", "in-flight", "unknown"}

RECURSIVE ExposureThrough(_, _, _)
ExposureThrough(month, dimension, request) ==
    IF request = 0
    THEN 0
    ELSE ExposureThrough(month, dimension, request - 1) +
         IF requestPeriod[request] # month THEN 0
         ELSE IF ActiveHold(request) THEN Bound(request)[dimension]
         ELSE charged[request][dimension]

Exposure(month, dimension) == ExposureThrough(month, dimension, 3)
Fits(request) ==
    \A dimension \in Dimensions :
        Exposure(period, dimension) + Bound(request)[dimension] <= Limit[dimension]

Init ==
    /\ period = 1
    /\ requestPeriod = [request \in Requests |-> 0]
    /\ phase = [request \in Requests |-> "new"]
    /\ quotedPeriod = [request \in Requests |-> 0]
    /\ verdict = [request \in Requests |-> "unseen"]
    /\ charged = [request \in Requests |-> Zero]

Quote(request) ==
    /\ Fault = "split-check"
    /\ phase[request] = "new" /\ Fits(request)
    /\ quotedPeriod[request] # period
    /\ quotedPeriod' = [quotedPeriod EXCEPT ![request] = period]
    /\ UNCHANGED <<period, requestPeriod, phase, verdict, charged>>

Reserve(request) ==
    /\ phase[request] = "new"
    /\ IF Fault = "split-check" THEN quotedPeriod[request] = period ELSE Fits(request)
    /\ requestPeriod' = [requestPeriod EXCEPT ![request] = period]
    /\ phase' = [phase EXCEPT ![request] = "held"]
    /\ UNCHANGED <<period, quotedPeriod, verdict, charged>>

Dispatch(request) ==
    /\ phase[request] = "held" /\ requestPeriod[request] = period
    /\ phase' = [phase EXCEPT ![request] = "in-flight"]
    /\ UNCHANGED <<period, requestPeriod, quotedPeriod, verdict, charged>>

ExpireOrLoseResponse(request) ==
    /\ phase[request] \in {"held", "in-flight"}
    /\ phase' = [phase EXCEPT ![request] =
          IF @ = "held" \/ Fault = "refund-unknown" THEN "void" ELSE "unknown"]
    /\ verdict' = [verdict EXCEPT ![request] =
          IF phase[request] = "held" THEN "no-effect" ELSE @]
    /\ UNCHANGED <<period, requestPeriod, quotedPeriod, charged>>

ObserveTarget(request, observed) ==
    /\ phase[request] \in {"in-flight", "unknown"} /\ verdict[request] = "unseen"
    /\ verdict' = [verdict EXCEPT ![request] = observed]
    /\ UNCHANGED <<period, requestPeriod, phase, quotedPeriod, charged>>

Settle(request) ==
    /\ phase[request] \in {"in-flight", "unknown"}
    /\ verdict[request] \in {"usage", "no-effect"}
    /\ phase' = [phase EXCEPT ![request] =
          IF verdict[request] = "usage" THEN "settled" ELSE "void"]
    /\ charged' = [charged EXCEPT ![request] =
          IF verdict[request] = "usage" THEN Actual(request) ELSE Zero]
    /\ UNCHANGED <<period, requestPeriod, quotedPeriod, verdict>>

NextPeriod ==
    /\ period = 1
    /\ period' = 2
    /\ UNCHANGED <<requestPeriod, phase, quotedPeriod, verdict, charged>>

Next ==
    \/ NextPeriod
    \/ \E request \in Requests :
        \/ Quote(request) \/ Reserve(request) \/ Dispatch(request)
        \/ ExpireOrLoseResponse(request) \/ Settle(request)
        \/ \E observed \in {"usage", "no-effect"} : ObserveTarget(request, observed)

Spec == Init /\ [][Next]_vars

TypeOK ==
    /\ period \in Periods
    /\ requestPeriod \in [Requests -> 0..2]
    /\ phase \in [Requests -> Phases]
    /\ quotedPeriod \in [Requests -> 0..2]
    /\ verdict \in [Requests -> {"unseen", "usage", "no-effect"}]
    /\ charged \in [Requests -> [tokens : 0..2, money : 0..2]]

HardCeilings ==
    \A month \in Periods :
        \A dimension \in Dimensions : Exposure(month, dimension) <= Limit[dimension]

UncertaintyKeepsHold ==
    \A request \in Requests : phase[request] = "void" => verdict[request] = "no-effect"

ChargeMatchesEvidence ==
    \A request \in Requests :
        IF phase[request] = "settled"
        THEN verdict[request] = "usage" /\ charged[request] = Actual(request)
        ELSE charged[request] = Zero

ReservationAttribution ==
    \A request \in Requests :
        /\ (phase[request] = "new") = (requestPeriod[request] = 0)
        /\ requestPeriod[request] <= period
=============================================================================
