# Run rules

1. The backend is chosen by `--backend`, then `design.json formal.backend`, then
   the `formal/tools.json` default, which is **Q3AFORMAL**. An unavailable
   backend exits with code 3 and requires a user decision: install Q3AFORMAL,
   or switch to SymbiYosys, Yosys or a commercial tool. There is no automatic
   fallback.
2. Each property runs as its own backend invocation, isolated so that an
   unsupported property cannot break the others. BMC and proof phases are
   reported separately.
3. Each domain's reset is forced for its own `cycles` edges of its own clock,
   independently. After that it is a free input
   unless `scope.reset_plan` is `initial_only`. `depth` must exceed
   `reset_cycles` and the minimum depth of each kind, and must be large enough
   for every activation cover to be reached.
4. `BMC_PASS` is not a proof. `PROVEN` requires an unbounded engine
   (induction/PDR) to succeed, with vacuity not detected.
5. Every assertion with a trigger or guard is checked for activation. A pass
   with an unreachable trigger is `VACUOUS_PASS` and blocks.
6. A cover that is not reached is `NOT_REACHED_WITHIN_BOUND` unless the backend
   proves it unreachable. A `VACUOUS` assumption blocks at any severity.
7. Timeouts, tool errors, unsupported constructs and unparseable output are
   `TIMEOUT`/`ERROR`, never a pass.
8. A commercial backend is trusted only after its `result_pattern` has been
   checked against a known PASS and a known FAIL log.
9. Each result records the counterexample, log path, script path, backend
   version, profile/engine and effective depth. Stale traces are deleted before
   a run.
10. Clocks are independent (asynchronous) unless declared with `source` +
    `divide_by`. Yosys `sat` refuses more than one clock; SymbiYosys runs
    `multiclock on`; Q3AFORMAL uses the event-mask profile.
