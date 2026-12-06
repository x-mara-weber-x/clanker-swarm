---- MODULE MCCalls ----
\* The configurations of the model (python -m clankerswarm.tla):
\* - MCCalls.cfg, the exhaustive safety check (record §10.4): one lead, three workers, depth 2, a budget of two turns,
\*   one crash per process, symmetry on the workers. Every process dies at most once: the engine once, every worker
\*   session once, a resumed worker being a new session (MaxRestarts = 1: a call crashes, is resumed, crashes again
\*   and is quarantined). No view: TLC checks the invariants only on a state whose view it has not seen, and the
\*   invariants read what the view drops (a delivered question's answer, a closed call's restarts and effect mark),
\*   so a state violating one could share its view with a state already seen and go unchecked.
\* - MCLive.cfg, the liveness check under fairness: the same configuration with the view, without symmetry (TLC's
\*   liveness check is unsound with it), its call ids and keys taken in order instead (OrderedIds). The view is sound
\*   here: two states with one view enable the same actions, their successors again share a view (it drops only what
\*   no action reads), no step changes only what it drops, and the properties read only what it keeps; so the
\*   state graph TLC builds on it is the model's own, up to that bisimulation.
\* - Traces.cfg, the trace generation: TraceSpec (Next and the re-attaching call), the MCCalls constants.
\* The checks leave `last` put (Traced = FALSE): it only names the step taken, and would multiply the states.
EXTENDS Calls

CONSTANTS w1, w2, w3, k1, k2

MCSymmetry == Permutations({w1, w2, w3})

\* The view keeps what any later step can read and drops the rest: `last`, which only names the step taken; of a
\* closed call, its effect mark, restarts, process and crash mark (never read again; its turns past the budget stay,
\* BudgetHeld reads them); of a delivered wait or question, its contents (only the delivery is read); a tree's
\* spending, kept on its root call
LiveCall(c) == IF calls[c].status = "closed"
               THEN [p |-> calls[c].parent, r |-> calls[c].root, k |-> calls[c].key, o |-> calls[c].outcome,
                     v |-> over[c]]
               ELSE <<calls[c], effects[c].state, alive[c], over[c], c \in crashes.started>>
LiveWait(p) == IF waits[p].delivered THEN "delivered" ELSE waits[p]
LiveQuestion(q) == IF questions[q].delivered THEN "delivered" ELSE questions[q]
MCView == <<[c \in DOMAIN calls |-> LiveCall(c)], [p \in DOMAIN waits |-> LiveWait(p)],
            [q \in DOMAIN questions |-> LiveQuestion(q)], received, alive[Engine], awaited, crashes.engine,
            [c \in DOMAIN calls |-> IF calls[c].root = c THEN spent[c] ELSE 0]>>
====
