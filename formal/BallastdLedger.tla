------------------------- MODULE BallastdLedger -------------------------
EXTENDS Integers, FiniteSets, Sequences
CONSTANT Fault
Clients == {1, 2}
Pools == {"ram", "gpu"}
Floor == 1
Charge == 2
Hold == 2
Targets == <<"resident", "resident">>

\* wal is the durable request table. The live lease index is volatile.
\* hold is one memory reservation for a job the daemon does not launch: "flat"
\* while nothing says which memory is the job's, "scoped" once it is attributed.
\* cool marks a request whose profile was evicted a moment ago, and ending that the
\* evicted instance is still stopping. The daemon forgets both when it crashes, like live.
\* used is what a launched request's process has allocated and a sweep measured.
VARIABLES pool, wal, live, daemon, pressure, victim, credit, timers, unsafe,
          hold, holdPool, holdUse, used, cool, ending
holdVars == <<hold, holdPool, holdUse>>
coolVars == <<cool, ending>>
vars == <<pool, wal, live, daemon, pressure, victim, credit, timers, unsafe, holdVars, used, coolVars>>

Active == {i \in Clients : wal[i] \in {"admitted", "starting", "running"}}
InPool(d) == {i \in Active : pool[i] = d}
Starting(d) == {i \in InPool(d) : wal[i] = "starting"}
Switchers == {i \in Clients : wal[i] \in {"stopping", "verified"}}
Up == daemon # "down"
Held(d) == holdPool = d /\ hold \in {"flat", "scoped"}
Flat(d) == holdPool = d /\ hold = "flat"
Max(a, b) == IF a > b THEN a ELSE b
Loading(i) == IF wal[i] = "starting" THEN 1 ELSE 0
Unloaded(i, d) == IF i \in Starting(d) THEN 1 ELSE 0
Min(a, b) == IF a < b THEN a ELSE b

\* Resident uses its full charge. A STARTING or running client exposes what it
\* has used, from nothing to its charge. An admitted one has no process and owes
\* its entire charge.
Shown(i, d) == IF i \in InPool(d) /\ wal[i] \in {"starting", "running"} THEN used[i] ELSE 0
Observed(d) == Shown(1, d) + Shown(2, d)
Base(d) == 5 - (IF d = "ram" THEN 2 + pressure ELSE 0)
Available(d) == Base(d) + (IF d = "ram" THEN credit ELSE 0) - Observed(d)
                - (IF Held(d) THEN holdUse ELSE 0)
Owed(d) == Charge * Cardinality(InPool(d)) - Observed(d)
             + (IF Fault = "doubleStart" THEN Shown(1, d) * Loading(1) + Shown(2, d) * Loading(2)
                ELSE 0)
             - (IF Fault = "assumeStart" THEN (Charge - used[1]) * Unloaded(1, d)
                                             + (Charge - used[2]) * Unloaded(2, d)
                ELSE 0)
\* An attributed reservation owes only what its job does not use yet.
HoldOwed(d) ==
    CASE ~Held(d) \/ Fault = "forgetHold" -> 0
      [] Held(d) /\ Fault # "forgetHold" /\ (Flat(d) \/ Fault = "doubleHold") -> Hold
      [] OTHER -> IF Fault = "overHold" THEN Hold - holdUse ELSE Max(0, Hold - holdUse)
Headroom(d) ==
    LET h == Available(d) - Owed(d) - HoldOwed(d)
             + (IF Fault = "forget" THEN Charge * Cardinality(Starting(d)) ELSE 0)
             - (IF Fault = "double" THEN Observed(d) ELSE 0)
    IN IF Fault = "clamp" /\ h < 0 THEN 0 ELSE h

\* Independent oracle from physical capacity and distinct reservations.
Budget(d) == Base(d) + (IF d = "ram" /\ victim = "gone" THEN 2 ELSE 0)
             - Charge * Cardinality(InPool(d))
             - (IF Held(d) THEN Max(Hold, holdUse) ELSE 0)

Init ==
    /\ pool \in [Clients -> Pools]
    /\ wal = [i \in Clients |-> "pending"]
    /\ live = {} /\ timers = {} /\ unsafe = FALSE
    /\ daemon = "up" /\ pressure = 0
    /\ victim = "present" /\ credit = 0
    /\ hold = "none" /\ holdPool \in Pools /\ holdUse = 0
    /\ used = [i \in Clients |-> 0]
    /\ cool \in [Clients -> BOOLEAN]
    /\ ending \in {e \in [Clients -> BOOLEAN] : \A i \in Clients : e[i] => cool[i]}

SetPhase(i, p) == wal' = [wal EXCEPT ![i] = p]
Unlocked(i) == pool[i] # "ram" \/ Switchers \subseteq {i}

Admit(i) ==
    /\ wal[i] \in {"pending", "verified"} /\ Unlocked(i)
    /\ Headroom(pool[i]) >= Floor + (IF Fault = "overbook" THEN 0 ELSE Charge)
    /\ SetPhase(i, "admitted")
    /\ live' = live \cup {i} /\ timers' = timers \cup {i}
    /\ unsafe' = (Budget(pool[i]) - Charge < Floor)
    /\ UNCHANGED <<victim, credit, used>>

BeginSwitch(i) ==
    /\ wal[i] = "pending" /\ pool[i] = "ram" /\ victim = "present"
    /\ Headroom("ram") < Floor + Charge
    /\ ~cool[i] \/ Fault = "ignoreCool"
    /\ SetPhase(i, "stopping") /\ victim' = "stopping"
    /\ credit' = IF Fault = "earlyCredit" THEN Charge ELSE 0
    /\ timers' = IF Fault = "earlyTimer" THEN timers \cup {i} ELSE timers
    /\ UNCHANGED <<live, unsafe, used>>

Verify(i) ==
    /\ wal[i] = "stopping"
    /\ SetPhase(i, "verified") /\ victim' = "gone"
    /\ credit' = Charge * (IF Fault = "duplicate" THEN Len(Targets)
                           ELSE Cardinality({Targets[k] : k \in DOMAIN Targets}))
    /\ UNCHANGED <<live, timers, unsafe, used>>

Start(i) ==
    /\ wal[i] = "admitted"
    /\ Starting(pool[i]) = {} \/ Fault = "noGate"
    /\ Headroom(pool[i]) >= Floor \/ Fault = "skipCheck"
    /\ SetPhase(i, "starting")
    /\ unsafe' = (Budget(pool[i]) < Floor)
    /\ UNCHANGED <<live, timers, victim, credit, used>>

FinishStart(i) ==
    /\ wal[i] = "starting" /\ SetPhase(i, "running")
    /\ UNCHANGED <<live, timers, victim, credit, unsafe, used>>

\* Owner cancellation, rejection, stop failure or failed launch. Once
\* verified gone, the resident stays stopped. Roll back only the new lease.
Close(i, owner) ==
    /\ owner = i /\ wal[i] # "done"
    /\ SetPhase(i, "done")
    /\ live' = IF Fault = "leak" /\ wal[i] = "starting" THEN live ELSE live \ {i}
    /\ timers' = timers \ {i}
    /\ victim' = IF wal[i] = "stopping" THEN "present" ELSE victim
    /\ used' = [used EXCEPT ![i] = 0]
    /\ UNCHANGED <<credit, unsafe>>

\* A sweep measures a launched request: while it loads and afterwards, up or down.
LoadUse(i) ==
    /\ Up /\ wal[i] \in {"starting", "running"}
    /\ used' = [used EXCEPT ![i] = (used[i] + 1) % (Charge + 1)]
    /\ UNCHANGED <<pool, wal, live, daemon, pressure, victim, credit, timers, unsafe, holdVars, coolVars>>

Step(i) ==
    /\ Up /\ UNCHANGED <<daemon, pool, pressure, holdVars, coolVars>>
    /\ Admit(i) \/ BeginSwitch(i) \/ Verify(i) \/ Start(i) \/ FinishStart(i)
       \/ (\E owner \in Clients : Close(i, owner))

Crash ==
    /\ daemon = "up" /\ daemon' = "down" /\ live' = {}
    /\ cool' = [i \in Clients |-> FALSE] /\ ending' = [i \in Clients |-> FALSE]
    /\ UNCHANGED <<pool, wal, pressure, victim, credit, timers, unsafe, holdVars, used>>
Recover ==
    /\ daemon = "down" /\ daemon' = "recovered"
    /\ live' = IF Fault = "lose" THEN {} ELSE Active
    /\ UNCHANGED <<pool, wal, pressure, victim, credit, timers, unsafe, holdVars, used, coolVars>>
PressureChange ==
    /\ pressure' = 2 - pressure
    /\ UNCHANGED <<pool, wal, live, daemon, victim, credit, timers, unsafe, holdVars, used, coolVars>>
\* The evicted instance of a profile is verified gone: only now its cooldown runs.
Ended(i) ==
    /\ Up /\ ending[i] /\ ending' = [ending EXCEPT ![i] = FALSE]
    /\ UNCHANGED <<pool, wal, live, daemon, pressure, victim, credit, timers, unsafe, holdVars, used, cool>>
\* The cooldown of an evicted profile ends. Until then it may start, but evicts nobody.
CoolDown(i) ==
    /\ Up /\ cool[i] /\ cool' = [cool EXCEPT ![i] = FALSE]
    /\ ~ending[i] \/ Fault = "earlyCool"
    /\ UNCHANGED <<pool, wal, live, daemon, pressure, victim, credit, timers, unsafe, holdVars, used, ending>>

\* Everything but the reservation (and the verdict on the decision to make it).
HoldStep == UNCHANGED <<pool, wal, live, daemon, pressure, victim, credit, timers, holdPool, used, coolVars>>
Reserve ==
    /\ Up /\ hold = "none" /\ (holdPool # "ram" \/ Switchers = {})
    /\ Headroom(holdPool) >= Floor + Hold
    /\ hold' = "flat" /\ unsafe' = (Budget(holdPool) - Hold < Floor)
    /\ HoldStep /\ UNCHANGED holdUse
Attribute ==
    /\ Up /\ hold = "flat" /\ hold' = "scoped"
    /\ HoldStep /\ UNCHANGED <<holdUse, unsafe>>
\* The job allocates or frees whenever it likes, even beyond its reservation.
HoldUse ==
    /\ hold \in {"flat", "scoped"} /\ holdUse' \in (0..Hold + 1) \ {holdUse}
    /\ HoldStep /\ UNCHANGED <<hold, unsafe>>
Unreserve ==
    /\ Up /\ hold \in {"flat", "scoped"} /\ hold' = "gone" /\ holdUse' = 0
    /\ HoldStep /\ UNCHANGED unsafe

Next == Crash \/ Recover \/ PressureChange \/ Reserve \/ Attribute \/ HoldUse \/ Unreserve \/ (\E i \in Clients : LoadUse(i) \/ Ended(i) \/ CoolDown(i) \/ Step(i))
Spec == Init /\ [][Next]_vars /\ WF_vars(Recover)
        /\ (\A i \in Clients : WF_vars(Step(i)))

\* Without a flat reservation nothing is counted twice or forgotten. A flat one
\* costs exactly the memory its job already uses: never less than safe.
ExactLedger == \A d \in Pools : ~Flat(d) => Headroom(d) = Budget(d)
FlatHold == \A d \in Pools : Flat(d) => Headroom(d) = Budget(d) - Min(Hold, holdUse)
SafeDecision == ~unsafe
OneStartup == \A d \in Pools : Cardinality(Starting(d)) <= 1
LeaseRecovery == IF Up THEN live = Active ELSE live = {}
VerifiedCredit == victim = "gone" \/ credit = 0
UniqueCredit == credit <= Charge
VerifiedTimers == timers = Active /\ (timers \cap Switchers = {})
CoolEvictsNobody == \A i \in Clients : (cool[i] \/ ending[i]) => i \notin Switchers
CanAdvance == \A i \in Clients : (Up /\ wal[i] # "done") => ENABLED Step(i)
Progress == \A i \in Clients : (wal[i] # "done") ~> (wal[i] \in {"running","done"})
Recovery == (daemon = "down") ~> Up
=============================================================================
