# Review rules

Run the review after every verification run, before signoff. `fv.py run`
performs it automatically, and `fv.py pipeline` never skips it.

1. `CONSTRAINT_UNSAT` (a `VACUOUS` assumption) and `ASSERTION_VACUOUS` (a
   `VACUOUS_PASS`) are errors: the proofs they touch demonstrate nothing.
2. `FEATURE_NOT_DEMONSTRATED` is an error for a Mandatory feature that is
   `FAILING`, `BLOCKED_BY_QUESTION`, `NOT_CHECKED` or `NOT_EXERCISED`, and a
   warning otherwise.
3. A cover that is not reached is a warning: either the scenario is illegal or
   the depth/stimulus is insufficient. A feature whose scenario covers are all
   unreached stays `PARTIAL`, even when every assertion is proven and activated.
4. An assertion whose trigger or guard has no witness is a warning
   (`TRIGGER_UNCOVERED`/`GUARD_UNCOVERED`), and blocks signoff as
   `activation: UNCHECKED`.
5. A constant assertion is an error. A constant guard or assumption is a
   warning. Duplicates are warnings.
6. A generated file with a leftover parameter or raw temporal syntax is a
   generation error; report it as a skill bug if it persists.
7. `BOUNDED_ONLY` is informational, but the signoff report must state it.
8. The review never changes a verification status. It adds findings with an
   owner and an action, which also appear in `formal/reports/handoff.md`.
