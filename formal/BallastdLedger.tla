------------------------- MODULE BallastdLedger -------------------------
EXTENDS Integers, FiniteSets, Sequences
CONSTANT Fault
Clients == {1, 2}
Pools == {"ram", "gpu"}
Floor == 1
Charge == 2
Targets == <<"resident", "resident">>

\* wal is the durable request table. The live lease index is volatile.
VARIABLES pool, wal, live, daemon, pressure, victim, credit, timers, unsafe
vars == <<pool, wal, live, daemon, pressure, victim, credit, timers, unsafe>>

Active == {i \in Clients : wal[i] \in {"admitted", "starting", "running"}}
InPool(d) == {i \in Active : pool[i] = d}
Starting(d) == {i \in InPool(d) : wal[i] = "starting"}
Switchers == {i \in Clients : wal[i] \in {"stopping", "verified"}}
Up == daemon # "down"

\* Resident uses its full charge. Each running client exposes one unit.
\* STARTING and admitted clients expose zero and owe their entire charge.
Observed(d) == Cardinality({i \in InPool(d) : wal[i] = "running"})
Base(d) == 5 - (IF d = "ram" THEN 2 + pressure ELSE 0)
Available(d) == Base(d) + (IF d = "ram" THEN credit ELSE 0) - Observed(d)
Owed(d) == Charge * Cardinality(InPool(d)) - Observed(d)
Headroom(d) ==
    LET h == Available(d) - Owed(d)
             + (IF Fault = "forget" THEN Charge * Cardinality(Starting(d)) ELSE 0)
             - (IF Fault = "double" THEN Observed(d) ELSE 0)
    IN IF Fault = "clamp" /\ h < 0 THEN 0 ELSE h

\* Independent oracle from physical capacity and distinct reservations.
Budget(d) == Base(d) + (IF d = "ram" /\ victim = "gone" THEN 2 ELSE 0)
             - Charge * Cardinality(InPool(d))

Init ==
    /\ pool \in [Clients -> Pools]
    /\ wal = [i \in Clients |-> "pending"]
    /\ live = {} /\ timers = {} /\ unsafe = FALSE
    /\ daemon = "up" /\ pressure = 0
    /\ victim = "present" /\ credit = 0

SetPhase(i, p) == wal' = [wal EXCEPT ![i] = p]
Unlocked(i) == pool[i] # "ram" \/ Switchers \subseteq {i}

Admit(i) ==
    /\ wal[i] \in {"pending", "verified"} /\ Unlocked(i)
    /\ Headroom(pool[i]) >= Floor + (IF Fault = "overbook" THEN 0 ELSE Charge)
    /\ SetPhase(i, "admitted")
    /\ live' = live \cup {i} /\ timers' = timers \cup {i}
    /\ unsafe' = (Budget(pool[i]) - Charge < Floor)
    /\ UNCHANGED <<victim, credit>>

BeginSwitch(i) ==
    /\ wal[i] = "pending" /\ pool[i] = "ram" /\ victim = "present"
    /\ Headroom("ram") < Floor + Charge
    /\ SetPhase(i, "stopping") /\ victim' = "stopping"
    /\ credit' = IF Fault = "earlyCredit" THEN Charge ELSE 0
    /\ timers' = IF Fault = "earlyTimer" THEN timers \cup {i} ELSE timers
    /\ UNCHANGED <<live, unsafe>>

Verify(i) ==
    /\ wal[i] = "stopping"
    /\ SetPhase(i, "verified") /\ victim' = "gone"
    /\ credit' = Charge * (IF Fault = "duplicate" THEN Len(Targets)
                           ELSE Cardinality({Targets[k] : k \in DOMAIN Targets}))
    /\ UNCHANGED <<live, timers, unsafe>>

Start(i) ==
    /\ wal[i] = "admitted"
    /\ Starting(pool[i]) = {} \/ Fault = "noGate"
    /\ Headroom(pool[i]) >= Floor \/ Fault = "skipCheck"
    /\ SetPhase(i, "starting")
    /\ unsafe' = (Budget(pool[i]) < Floor)
    /\ UNCHANGED <<live, timers, victim, credit>>

FinishStart(i) ==
    /\ wal[i] = "starting" /\ SetPhase(i, "running")
    /\ UNCHANGED <<live, timers, victim, credit, unsafe>>

\* Owner cancellation, rejection, stop failure or failed launch. Once
\* verified gone, the resident stays stopped. Roll back only the new lease.
Close(i, owner) ==
    /\ owner = i /\ wal[i] # "done"
    /\ SetPhase(i, "done")
    /\ live' = IF Fault = "leak" /\ wal[i] = "starting" THEN live ELSE live \ {i}
    /\ timers' = timers \ {i}
    /\ victim' = IF wal[i] = "stopping" THEN "present" ELSE victim
    /\ UNCHANGED <<credit, unsafe>>

Step(i) ==
    /\ Up /\ UNCHANGED <<daemon, pool, pressure>>
    /\ Admit(i) \/ BeginSwitch(i) \/ Verify(i) \/ Start(i) \/ FinishStart(i)
       \/ (\E owner \in Clients : Close(i, owner))

Crash ==
    /\ daemon = "up" /\ daemon' = "down" /\ live' = {}
    /\ UNCHANGED <<pool, wal, pressure, victim, credit, timers, unsafe>>
Recover ==
    /\ daemon = "down" /\ daemon' = "recovered"
    /\ live' = IF Fault = "lose" THEN {} ELSE Active
    /\ UNCHANGED <<pool, wal, pressure, victim, credit, timers, unsafe>>
PressureChange ==
    /\ pressure' = 2 - pressure
    /\ UNCHANGED <<pool, wal, live, daemon, victim, credit, timers, unsafe>>

Next == Crash \/ Recover \/ PressureChange \/ (\E i \in Clients : Step(i))
Spec == Init /\ [][Next]_vars /\ WF_vars(Recover)
        /\ (\A i \in Clients : WF_vars(Step(i)))

ExactLedger == \A d \in Pools : Headroom(d) = Budget(d)
SafeDecision == ~unsafe
OneStartup == \A d \in Pools : Cardinality(Starting(d)) <= 1
LeaseRecovery == IF Up THEN live = Active ELSE live = {}
VerifiedCredit == victim = "gone" \/ credit = 0
UniqueCredit == credit <= Charge
VerifiedTimers == timers = Active /\ (timers \cap Switchers = {})
CanAdvance == \A i \in Clients : (Up /\ wal[i] # "done") => ENABLED Step(i)
Progress == \A i \in Clients : (wal[i] # "done") ~> (wal[i] \in {"running","done"})
Recovery == (daemon = "down") ~> Up
=============================================================================
