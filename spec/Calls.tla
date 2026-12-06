---- MODULE Calls ----
\* clankerswarm's call protocol (docs/superpowers/specs/2026-12-05-recursive-pipeline-design.md, §6.2 to §6.5 and
\* §10.4): the lead, the workers (one per call), the engine and the Stop hook acting on one durable store.
\*
\* The store's projection, which the code's store matches (the traces of `python -m clankerswarm.tla` replay it):
\*   calls[c]     = [status, parent, root, key, outcome, restarts]   (a call id is a worker: one session per call)
\*   waits[p]     = [waiter, on, mode, satisfied, delivered]          (the latest wait of the lead or of a worker)
\*   questions[q] = [asker, root, answered, delivered]                (q = <<call, kind>>: the call it is about and
\*                                                                     why it was asked; one of each kind per call)
\*   effects[c]   = [state]                                          (the side-effect mark of a call)
\*   alive[p]     for the lead, the engine and every worker
\*   spent[r]     for every root call r, in budget units (a turn ending in return or ask costs one)
\* The rest (over, received, awaited, crashes, last) is the model's own bookkeeping, never in the store.
\*
\* What it leaves out: the lead never crashes (the engine never launches, restarts or resumes it, §6.7); the 80 %
\* budget question, the watchdog's idle and open-calls rules and the hand-off note (Task 4's unit tests); a worker
\* asks at most once and marks at most one side effect, its turn in one order (call, await, ask, the effect,
\* return); only the turns ending in return or ask cost (one unit each), charged as they end.
\*
\* Crashes: each process dies at most once, since a dead process does not act. The engine crashes at most once and
\* is restarted; a resumed worker is a new session, which may crash in its turn, so a call crashes at most
\* MaxRestarts + 1 times, its last crash quarantining it (Fail).
EXTENDS Naturals, FiniteSets, TLC

CONSTANTS
    Workers,      \* the call ids (one worker session per call)
    Keys,         \* what a call is about: (skill, inputs, context) hashed; two calls of a parent with one key are identical
    Lead,         \* the lead process (the owner's session)
    Engine,       \* the engine process
    Budget,       \* the budget of a call tree, in turns
    MaxDepth,     \* the deepest call the model lets a worker make (the code has none; budgets and the watchdog bound it)
    MaxRestarts,  \* resumes of a crashed worker before the engine quarantines it (fails it and asks the lead)
    OrderedIds,   \* TRUE: a new call takes the next free id and the next free key (FreeIds, FreeKeys); FALSE: any
    Traced        \* TRUE: `last` names each step (the traces); FALSE: it stays put (the checks: fewer states)

VARIABLES calls, waits, questions, effects, alive, spent, over, received, awaited, crashes, last

vars == <<calls, waits, questions, effects, alive, spent, over, received, awaited, crashes, last>>

Processes == {Lead, Engine} \cup Workers
Waiters == {Lead} \cup Workers
Statuses == {"queued", "starting", "running", "waiting", "closed"}
\* Why a question was asked: a worker's own question, a side effect started and not done on resume, a call the engine
\* failed, a tree whose budget is spent
Kinds == {"ask", "effect", "failed", "budget"}
\* The questions the lead consumes itself: about a call already closed, which nobody waits on
LeadKinds == {"failed", "budget"}

Open(c) == calls[c].status /= "closed"
Running(c) == c \in DOMAIN calls /\ calls[c].status = "running" /\ alive[c]
\* A worker of c's tree may begin a turn: its tree's budget is not spent
UnderBudget(c) == spent[calls[c].root] < Budget
Asked(c, kind) == <<c, kind>> \in DOMAIN questions
Cleared(c, kind) == Asked(c, kind) /\ questions[<<c, kind>>].answered

RECURSIVE Depth(_)
Depth(c) == IF calls[c].parent = Lead THEN 1 ELSE 1 + Depth(calls[c].parent)

RECURSIVE Below(_, _)
\* d is a descendant of c
Below(d, c) == calls[d].parent = c \/ (calls[d].parent /= Lead /\ Below(calls[d].parent, c))

Children(p) == {c \in DOMAIN calls : calls[c].parent = p}
Tree(r) == {c \in DOMAIN calls : calls[c].root = r}

\* An awaited id is done: a call closed, a question answered
Done(x, cs, qs) == IF x \in Workers THEN cs[x].status = "closed" ELSE qs[x].answered
Sat(on, mode, cs, qs) == IF mode = "all" THEN \A x \in on : Done(x, cs, qs) ELSE \E x \in on : Done(x, cs, qs)

\* Every open wait re-read against the new store (the store's `ready`, on each close and each answer)
Refresh(ws, cs, qs) == [p \in DOMAIN ws |->
    IF ws[p].delivered THEN ws[p] ELSE [ws[p] EXCEPT !.satisfied = Sat(ws[p].on, ws[p].mode, cs, qs)]]

Did(op, args) == last' = IF Traced THEN [op |-> op, args |-> args] ELSE "-"

\* A new question about c
Ask1(c, kind) ==
    /\ questions' = questions @@ (<<c, kind>> :> [asker |-> c, root |-> calls[c].root, answered |-> FALSE,
                                                  delivered |-> FALSE])
    /\ received' = received @@ (<<c, kind>> :> 0)

\* The waiter p takes its wait w: its answered questions are delivered (counted in received), its closed calls are
\* not awaited again
Take(p, w) ==
    /\ questions' = [q \in DOMAIN questions |->
                        IF q \in w.on THEN [questions[q] EXCEPT !.delivered = TRUE] ELSE questions[q]]
    /\ received' = [q \in DOMAIN received |-> IF q \in w.on THEN received[q] + 1 ELSE received[q]]
    /\ awaited' = [awaited EXCEPT ![p] = @ \cup {x \in w.on \cap Workers : calls[x].status = "closed"}]

\* The calls of gone closed, failed, and their processes ended
CloseFailed(gone) ==
    /\ calls' = [d \in DOMAIN calls |->
                    IF d \in gone THEN [calls[d] EXCEPT !.status = "closed", !.outcome = "failed"] ELSE calls[d]]
    /\ alive' = [p \in Processes |-> IF p \in gone THEN FALSE ELSE alive[p]]

Init ==
    /\ calls = [c \in {} |-> 0]
    /\ waits = [p \in {} |-> 0]
    /\ questions = [q \in {} |-> 0]
    /\ effects = [c \in Workers |-> [state |-> "none"]]
    /\ alive = [p \in Processes |-> p \in {Lead, Engine}]
    /\ spent = [c \in Workers |-> 0]
    /\ over = [c \in Workers |-> 0]
    /\ received = [q \in {} |-> 0]
    /\ awaited = [p \in Waiters |-> {}]
    /\ crashes = [engine |-> 0, started |-> {}]
    /\ last = IF Traced THEN [op |-> "Init", args |-> [none |-> TRUE]] ELSE "-"

----
\* The lead and the workers

\* A worker goes in one order, each step optional: call, await (again for the children still open), ask, mark a side
\* effect around doing it, return. The lead calls while it does not wait.
Idle(p) == p \in DOMAIN waits => waits[p].delivered
Calling(c) == Running(c) /\ c \notin DOMAIN waits /\ ~Asked(c, "ask") /\ effects[c].state = "none"
CanCall(p) == IF p = Lead THEN Idle(Lead) ELSE Calling(p) /\ Depth(p) < MaxDepth

\* The ids a new call may take, and the keys a call of p may have. Ids are names only, and a key is only ever compared
\* with the keys of its open siblings: taking the next free one in a fixed order drops no behaviour but its renamings,
\* which keeps the liveness check small without a symmetry reduction (unsound there)
FreeIds == IF OrderedIds THEN {CHOOSE c \in Workers \ DOMAIN calls : TRUE} ELSE Workers \ DOMAIN calls
FreeKeys(p) == LET free == {k \in Keys : ~\E c \in Children(p) : Open(c) /\ calls[c].key = k}
               IN IF OrderedIds /\ free /= {} THEN {CHOOSE k \in free : TRUE} ELSE free

\* p calls with key k: a new call is queued, unless p has an open call with that key (then Reattach)
Call(p, k) ==
    /\ CanCall(p)
    /\ k \in FreeKeys(p)
    /\ Workers \ DOMAIN calls /= {}
    /\ \E c \in FreeIds :
        /\ calls' = calls @@ (c :> [status |-> "queued", parent |-> p,
                                    root |-> IF p = Lead THEN c ELSE calls[p].root,
                                    key |-> k, outcome |-> "none", restarts |-> 0])
        /\ Did("Call", [caller |-> p, key |-> k, call |-> c, reattached |-> FALSE])
    /\ UNCHANGED <<waits, questions, effects, alive, spent, over, received, awaited, crashes>>

\* An identical call while the first is open (a restarted parent issuing it again): the store returns the open call
\* and changes nothing. Only the traces take it (TraceNext): it changes nothing but `last`.
Reattach(p, k) ==
    /\ CanCall(p)
    /\ \E c \in Children(p) :
        /\ Open(c) /\ calls[c].key = k
        /\ Did("Call", [caller |-> p, key |-> k, call |-> c, reattached |-> TRUE])
    /\ UNCHANGED <<calls, waits, questions, effects, alive, spent, over, received, awaited, crashes>>

\* p awaits every child not yet delivered to it, all or any; already satisfied when they are closed (the lost
\* wake-up: a child closed before the wait was registered)
Await(p) ==
    /\ IF p = Lead THEN TRUE ELSE Running(p) /\ ~Asked(p, "ask") /\ effects[p].state = "none"
    /\ Idle(p)
    /\ LET on == Children(p) \ awaited[p] IN
        /\ on /= {}
        /\ \E mode \in {"all", "any"} :
            /\ waits' = [x \in DOMAIN waits \cup {p} |->
                            IF x = p THEN [waiter |-> p, on |-> on, mode |-> mode, delivered |-> FALSE,
                                           satisfied |-> Sat(on, mode, calls, questions)]
                            ELSE waits[x]]
            /\ Did("Await", [waiter |-> p, on |-> on, mode |-> mode])
    /\ calls' = IF p = Lead THEN calls ELSE [calls EXCEPT ![p].status = "waiting"]
    /\ UNCHANGED <<questions, effects, alive, spent, over, received, awaited, crashes>>

\* A live waiter takes its satisfied wait: the Stop hook's block reason for a worker, the lead's long poll. For a
\* worker it begins a turn, which the Stop hook refuses once the tree's budget is spent (the tree is left to StopTree)
Wake(p) ==
    /\ p \in DOMAIN waits
    /\ waits[p].satisfied /\ ~waits[p].delivered
    /\ IF p = Lead THEN TRUE ELSE alive[p] /\ calls[p].status = "waiting" /\ UnderBudget(p)
    /\ waits' = [waits EXCEPT ![p].delivered = TRUE]
    /\ calls' = IF p = Lead THEN calls ELSE [calls EXCEPT ![p].status = "running"]
    /\ Take(p, waits[p])
    /\ Did("Wake", [waiter |-> p])
    /\ UNCHANGED <<effects, alive, spent, over, crashes>>

\* The turn that ends with a verb handing control back (return, ask) costs one unit of the tree's budget, charged as
\* it ends, whatever the tree has spent by then: the turn in flight is paid. A turn ending with the budget already
\* spent counts in `over` (BudgetHeld)
Spend(c) ==
    /\ spent' = [spent EXCEPT ![calls[c].root] = @ + 1]
    /\ over' = [over EXCEPT ![c] = IF spent[calls[c].root] >= Budget THEN @ + 1 ELSE @]

\* A worker returns its outcome, once; its children are all closed by then
Return(c) ==
    /\ Running(c)
    /\ \A d \in Children(c) : ~Open(d)
    /\ Spend(c)
    /\ calls' = [calls EXCEPT ![c] = [@ EXCEPT !.status = "closed", !.outcome = "ok"]]
    /\ alive' = [alive EXCEPT ![c] = FALSE]
    /\ waits' = Refresh(waits, calls', questions)
    /\ Did("Return", [call |-> c])
    /\ UNCHANGED <<questions, effects, received, awaited, crashes>>

\* A worker asks the lead and awaits the answer
Ask(c) ==
    /\ Running(c)
    /\ ~Asked(c, "ask") /\ effects[c].state = "none"
    /\ Spend(c)
    /\ Ask1(c, "ask")
    /\ waits' = [x \in DOMAIN waits \cup {c} |->
                    IF x = c THEN [waiter |-> c, on |-> {<<c, "ask">>}, mode |-> "all", satisfied |-> FALSE,
                                   delivered |-> FALSE]
                    ELSE waits[x]]
    /\ calls' = [calls EXCEPT ![c].status = "waiting"]
    /\ Did("Ask", [call |-> c, question |-> <<c, "ask">>])
    /\ UNCHANGED <<effects, alive, awaited, crashes>>

\* The lead answers a question; one about a closed call (a failure, a budget stop) is the lead's own, delivered as it
\* is answered
Answer(q) ==
    /\ q \in DOMAIN questions
    /\ ~questions[q].answered
    /\ LET own == q[2] \in LeadKinds IN
        /\ questions' = [questions EXCEPT ![q] = [@ EXCEPT !.answered = TRUE, !.delivered = own]]
        /\ received' = [received EXCEPT ![q] = IF own THEN @ + 1 ELSE @]
    /\ waits' = Refresh(waits, calls, questions')
    /\ Did("Answer", [question |-> q])
    /\ UNCHANGED <<calls, effects, alive, spent, over, awaited, crashes>>

\* A worker marks its side effect before and after doing it
EffectStart(c) ==
    /\ Running(c)
    /\ effects[c].state = "none"
    /\ effects' = [effects EXCEPT ![c].state = "started"]
    /\ Did("EffectStart", [call |-> c])
    /\ UNCHANGED <<calls, waits, questions, alive, spent, over, received, awaited, crashes>>

EffectDone(c) ==
    /\ Running(c)
    /\ effects[c].state = "started"
    /\ effects' = [effects EXCEPT ![c].state = "done"]
    /\ Did("EffectDone", [call |-> c])
    /\ UNCHANGED <<calls, waits, questions, alive, spent, over, received, awaited, crashes>>

\* A process dies, once (a dead process does not act): a worker's session mid-turn or held at its wait (or ending
\* without returning), or the engine, once in a behaviour. `crashes.started` keeps the calls whose session died with
\* their side effect started and not done (NoEffectTwice)
Crash(p) ==
    /\ IF p = Engine THEN alive[p] /\ crashes.engine = 0
                     ELSE p \in DOMAIN calls /\ alive[p] /\ calls[p].status \in {"running", "waiting"}
    /\ alive' = [alive EXCEPT ![p] = FALSE]
    /\ crashes' = IF p = Engine THEN [crashes EXCEPT !.engine = 1]
                  ELSE IF effects[p].state = "started" THEN [crashes EXCEPT !.started = @ \cup {p}]
                  ELSE crashes
    /\ Did("Crash", [process |-> p])
    /\ UNCHANGED <<calls, waits, questions, effects, spent, over, received, awaited>>

\* The next clankerswarm command finds the engine gone and starts it again; it resumes from the store
Restart ==
    /\ ~alive[Engine]
    /\ alive' = [alive EXCEPT ![Engine] = TRUE]
    /\ Did("Restart", [process |-> Engine])
    /\ UNCHANGED <<calls, waits, questions, effects, spent, over, received, awaited, crashes>>

----
\* The engine

\* The engine takes a queued call and asks the host for its worker
Start(c) ==
    /\ alive[Engine]
    /\ c \in DOMAIN calls /\ calls[c].status = "queued"
    /\ calls' = [calls EXCEPT ![c].status = "starting"]
    /\ Did("Start", [call |-> c])
    /\ UNCHANGED <<waits, questions, effects, alive, spent, over, received, awaited, crashes>>

\* A dead worker the engine may resume: within its restarts, its wait (if any) satisfied, and a side effect started
\* and not done cleared by the lead
Resumable(c) ==
    /\ calls[c].status \in {"running", "waiting"}
    /\ calls[c].restarts < MaxRestarts
    /\ calls[c].status = "waiting" => waits[c].satisfied

\* The worker's session comes up: launched the first time (starting), or resumed after a crash (`--resume`, its
\* session id kept) with its satisfied wait and the lead's answer about its side effect as the prompt. Either begins a
\* turn: never once the tree's budget is spent (the tree is left to StopTree)
Resume(c) ==
    /\ alive[Engine]
    /\ c \in DOMAIN calls /\ ~alive[c]
    /\ UnderBudget(c)
    /\ \/ /\ calls[c].status = "starting"
          /\ calls' = [calls EXCEPT ![c].status = "running"]
          /\ UNCHANGED <<waits, questions, received, awaited>>
       \/ /\ Resumable(c)
          /\ effects[c].state = "started" => Cleared(c, "effect")
          /\ LET w == IF calls[c].status = "waiting" THEN waits[c]
                      ELSE [on |-> {}]
                 effectQ == IF Asked(c, "effect") /\ ~questions[<<c, "effect">>].delivered
                            THEN {<<c, "effect">>} ELSE {}
             IN /\ calls' = [calls EXCEPT ![c] = [@ EXCEPT !.status = "running", !.restarts = @ + 1]]
                /\ waits' = IF calls[c].status = "waiting" THEN [waits EXCEPT ![c].delivered = TRUE] ELSE waits
                /\ Take(c, [on |-> w.on \cup effectQ])
    /\ alive' = [alive EXCEPT ![c] = TRUE]
    /\ Did("Resume", [call |-> c])
    /\ UNCHANGED <<effects, spent, over, crashes>>

\* A crashed worker with a side effect started and not done: the engine asks the lead and holds the resume
HoldResume(c) ==
    /\ alive[Engine]
    /\ c \in DOMAIN calls /\ ~alive[c]
    /\ Resumable(c)
    /\ effects[c].state = "started" /\ ~Asked(c, "effect")
    /\ Ask1(c, "effect")
    /\ Did("HoldResume", [call |-> c, question |-> <<c, "effect">>])
    /\ UNCHANGED <<calls, waits, effects, alive, spent, over, awaited, crashes>>

\* The engine fails a call, with every open call below it, and asks the lead: the host could not start its worker,
\* or its worker died past its restarts (a crash loop, or a session that ended without returning)
Fail(c) ==
    /\ alive[Engine]
    /\ c \in DOMAIN calls /\ ~alive[c]
    /\ \/ calls[c].status = "starting"
       \/ calls[c].status \in {"running", "waiting"} /\ calls[c].restarts >= MaxRestarts
    /\ LET gone == {c} \cup {d \in DOMAIN calls : Open(d) /\ Below(d, c)} IN
        /\ CloseFailed(gone)
        /\ Did("Fail", [call |-> c, closed |-> gone, question |-> <<c, "failed">>])
    /\ Ask1(c, "failed")
    /\ waits' = Refresh(waits, calls', questions')
    /\ UNCHANGED <<effects, spent, over, awaited, crashes>>

\* The budget spent: the engine stops every open call of the tree and asks the lead once
StopTree(r) ==
    /\ alive[Engine]
    /\ r \in DOMAIN calls /\ calls[r].root = r
    /\ spent[r] >= Budget
    /\ \E c \in Tree(r) : Open(c)
    /\ LET gone == {c \in Tree(r) : Open(c)} IN
        /\ CloseFailed(gone)
        /\ Did("StopTree", [root |-> r, closed |-> gone, question |-> <<r, "budget">>])
    /\ Ask1(r, "budget")
    /\ waits' = Refresh(waits, calls', questions')
    /\ UNCHANGED <<effects, spent, over, awaited, crashes>>

----

LeadNext == \/ \E k \in Keys : Call(Lead, k)
            \/ Await(Lead) \/ Wake(Lead)
            \/ \E q \in DOMAIN questions : Answer(q)
WorkerNext(c) == \/ \E k \in Keys : Call(c, k)
                 \/ Await(c) \/ Wake(c) \/ Return(c) \/ Ask(c)
                 \/ EffectStart(c) \/ EffectDone(c) \/ Crash(c)
EngineNext == \/ Crash(Engine) \/ Restart
              \/ \E c \in Workers : Start(c) \/ Resume(c) \/ HoldResume(c) \/ Fail(c) \/ StopTree(c)

Next == LeadNext \/ (\E c \in Workers : WorkerNext(c)) \/ EngineNext

\* Weak fairness of the engine's and the lead's actions, each on its own, and of a worker's delivery, side effect
\* and return: a worker that can return eventually does (else the watchdog's idle rule asks the lead, outside the
\* model)
Fairness ==
    /\ WF_vars(Restart)
    /\ \A c \in Workers : /\ WF_vars(Start(c)) /\ WF_vars(Resume(c)) /\ WF_vars(HoldResume(c)) /\ WF_vars(Fail(c))
                          /\ WF_vars(StopTree(c)) /\ WF_vars(Wake(c)) /\ WF_vars(Return(c)) /\ WF_vars(EffectDone(c))
    /\ WF_vars(Wake(Lead))
    /\ WF_vars(\E q \in DOMAIN questions : Answer(q))

Spec == Init /\ [][Next]_vars /\ Fairness

\* The traces' spec: Next and the re-attaching call
TraceNext == Next \/ \E p \in Waiters, k \in Keys : Reattach(p, k)
TraceSpec == Init /\ [][TraceNext]_vars

----
\* Safety: the six invariants of record §10.3

TypeOK ==
    /\ DOMAIN calls \subseteq Workers
    /\ \A c \in DOMAIN calls : /\ calls[c].status \in Statuses
                               /\ calls[c].outcome \in {"none", "ok", "failed"}
                               /\ calls[c].parent \in {Lead} \cup DOMAIN calls
                               /\ calls[c].root \in DOMAIN calls
                               /\ calls[c].key \in Keys
                               /\ calls[c].restarts \in 0..MaxRestarts
    /\ DOMAIN waits \subseteq Waiters
    /\ \A p \in DOMAIN waits : waits[p].waiter = p /\ waits[p].mode \in {"all", "any"}
    /\ DOMAIN questions \subseteq (DOMAIN calls) \X Kinds
    /\ DOMAIN received = DOMAIN questions
    /\ \A c \in Workers : effects[c].state \in {"none", "started", "done"}
    /\ alive \in [Processes -> BOOLEAN]
    /\ spent \in [Workers -> Nat]
    /\ over \in [Workers -> Nat]
    /\ crashes.engine \in {0, 1} /\ crashes.started \subseteq DOMAIN calls

\* 1. A closed call has an outcome, an open one none, and nothing below a closed call is open
AllClosedWhenDone ==
    \A c \in DOMAIN calls :
        /\ (calls[c].status = "closed") <=> (calls[c].outcome /= "none")
        /\ calls[c].status = "closed" => \A d \in DOMAIN calls : Below(d, c) => ~Open(d)

\* 2. No two open calls of one parent share a key
NoDuplicateChild ==
    \A c, d \in DOMAIN calls :
        (c /= d /\ Open(c) /\ Open(d) /\ calls[c].parent = calls[d].parent) => calls[c].key /= calls[d].key

\* 3. A worker whose session died with its side effect started and not done runs again only once the lead was asked
\*    and answered (it never redoes the effect blindly)
NoEffectTwice ==
    \A c \in DOMAIN calls :
        (Running(c) /\ effects[c].state = "started" /\ c \in crashes.started) => Cleared(c, "effect")

\* 4. Every answer reaches its asker at most once, and only once answered
AnswerDeliveredOnce ==
    \A q \in DOMAIN questions : /\ received[q] <= 1
                                /\ questions[q].delivered => questions[q].answered
                                /\ (received[q] = 1) <=> questions[q].delivered

\* 5. A tree never spends past its budget by more than the turns in flight when it was spent: every worker of it
\*    ends at most one turn past the budget, so a tree's spending is at most Budget + one turn per worker
BudgetHeld ==
    /\ \A c \in Workers : over[c] <= 1
    /\ \A r \in DOMAIN calls : calls[r].root = r =>
           spent[r] <= Budget + Cardinality({c \in Tree(r) : over[c] = 1})

\* 6. No call is failed without a question to the lead about it, an ancestor or its tree's budget
NoSilentKill ==
    \A c \in DOMAIN calls :
        calls[c].outcome = "failed" =>
            \E q \in DOMAIN questions : q[2] \in LeadKinds /\ (q[1] = c \/ Below(c, q[1]))

\* Liveness (MCLive.cfg). Every behaviour of the model ends (a finite number of calls, crashes and questions), so
\* "eventually always" is "eventually": every call closes, no satisfied wait stays undelivered, every question is
\* answered (a budget stop asks too, so a stopped tree's questions are answered as well).
EventuallyAllClosed == <>[](\A c \in DOMAIN calls : calls[c].status = "closed")
WakeAfterSatisfaction ==
    <>[](\A p \in DOMAIN waits : waits[p].satisfied /\ ~waits[p].delivered => p /= Lead /\ calls[p].status = "closed")
QuestionsSettle == <>[](\A q \in DOMAIN questions : questions[q].answered)
====
