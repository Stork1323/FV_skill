# SVA Writing and generation rules

Use this rule when translating a requirement into a contract property and when
reviewing the rendered checker. Write portable expressions and timing fields in
the contract. The SystemVerilog below shows the resulting checker style.

## Give each property one job

- **Assert a DUT obligation.** Give each independently failing behavior a stable
  property ID, a requirement ID and a title that states the observable result.
  "acknowledges a request within two to four cycles" identifies a failure more
  precisely than "Check handshake." Keep the evidence quote in the contract.
- **Assume an environment obligation.** Cite the interface clause that requires
  the stimulus restriction. A DUT output may qualify when an input rule
  applies. Keep the DUT's response as an assertion so a missing response can fail.
- **Cover a reachable event.** For a conditional assertion, cover its full
  trigger under the same clock, reset, guards and assumptions. A cover of
  `req ##[2:4] ack` in native SVA asks for a completed transaction. A cover of
  `req` asks whether the assertion ever starts. Use the cover that answers the
  review question. The contract's `cover` kind accepts a sampled predicate.
  See [Write covers that show the function](#write-covers-that-show-the-function).
- **Write each check once.** Two spec points that require the same behaviour
  (a feature and its requirement, a requirement and the spec's SVA or invariant
  row) share one property: the other item lists it in `covered_by`. Two
  properties are the same check when role, clock, reset handling and timing
  match and the conditions are logically equivalent, however they are written
  (`!valid || aligned` and `valid |-> aligned`). `fv.py analyze` rejects them
  (`PROPERTY_DUPLICATE`). The auto activation covers follow the same rule: one
  `ACT-*` per distinct trigger.

## Write covers that show the function

An assertion says what must never go wrong; a cover says that something worth
seeing actually happens. Proven assertions with no reached cover can still mean
the environment never let the design do anything.

- **Cover the scenario, not only its start.** The auto `ACT-*` covers show each
  check was triggered. Each feature also needs an explicit cover of its main
  scenario: the transfer completed, the FIFO went full and drained, the counter
  wrapped. A feature whose only reached covers are `ACT-*` stays `PARTIAL`.
- **Write a cover as a conjunction.** `a && b` asks for a trace where both
  hold. `!a || b` and `a ? b : 1'b1` are reached by any trace where `a` is
  false and show nothing (`COVER_IMPLICATION_SHAPE`).
- **Cover the design's reaction.** A cover over inputs only shows the
  assumptions allow the stimulus (useful to check they are not too tight), not
  that the design handles it (`COVER_INPUT_ONLY`). Read an output or a spec
  model.
- **Plan the covers by category**, from the spec: the main scenario;
  boundaries (empty, full, the maximum count, a wrap, the first and last
  entry); each state transition the spec names; back-to-back events (two
  transfers on consecutive cycles, a request in the cycle a response leaves);
  and crosses the spec ties together (a write while full, a load in the same
  cycle as a count). A sequence (`a` then `b` two cycles later) is a cover over
  `prev` or a spec model, since the contract `cover` is a sampled predicate.

## Checker layout

Use two spaces per indentation level. Put the property ID, requirement ID and
title in a single comment above the label. Keep the existing `fv_` label derived
from the property ID so reports and waveforms can refer to the same check.

Put the role keyword on the label line, `property (` on the same line, and the
`@(posedge clk ...)` sampling on the next line. For an assertion, put
`disable iff (...)` on the sampling line, and indent the implication operator and
consequent one additional level. Align the closing parenthesis with the label. Put
a blank line between properties.

Use spaces around binary operators. Keep `##[2:4]`, `[*3]` and bit selects
adjacent to the operator and add parentheses for precedence, especially a disjunction
used as one part of a guard. Group compound operands explicitly, especially masks
and selects. Match literal widths and signedness to the interface or use
arithmetic operators for masks.

```systemverilog
// ASM-REQ-010-01 [REQ-010] The interface keeps request and cancel mutually exclusive
fv_asm_req_010_01: assume property (
  @(posedge clk) disable iff (!rst_n)
  (!(req && cancel))
);

// PRP-REQ-011-01 [REQ-011] A request receives an acknowledgment in two to four cycles
fv_prp_req_011_01: assert property (
  @(posedge clk) disable iff (!rst_n)
  (req)
  |-> ##[2:4] (ack)
) else $error("formal-sva: PRP-REQ-011-01 failed");

// COV-REQ-011-01 [REQ-011] A request is reachable after reset
fv_cov_req_011_01: cover property (
  @(posedge clk) disable iff (!rst_n)
  (req)
);
```

## Translate clock cycles before choosing syntax

Let `t` be the sampled edge where the trigger matches. For a multi-cycle
antecedent, count from the **last edge of the match**. Endpoints are inclusive.

| Required observation | Native SVA body | Contract representation |
|---|---|---|
| `ack` is high at `t` whenever `req` is high | `req \|-> ack` | `always` with `when` and `expr` |
| `ack` is high at `t+1` | `req \|=> ack` | `next` with `trigger` and `expr` |
| `ack` is high at `t+2` | `req \|-> ##2 ack` | `response` with both delays set to 2 |
| `ack` is high at least once from `t+2` through `t+4` | `req \|-> ##[2:4] ack` | `response` with delays 2 and 4 |
| `data` holds its trigger value at `t+1`, `t+2` and `t+3` | `stall \|=> $stable(data)[*3]` | `stability` with `cycles` set to 3 |
| `data` and `valid` hold while stalled, up to and including the accepting edge | `valid && !ready \|=> $stable(data) && valid` | `stability` (`signal: data`, `cycles: 1`, trigger `valid && !ready`) plus `next` (`expr: valid`) |

- In a single clock domain `|=>` already advances one edge. Adding `##2`
  after it puts the check at `t+3`. A bare sequence such as `req ##2 ack`
  requires `req` at the start of a match. Use implication for a conditional
  obligation that only starts when `req` holds.
- A level trigger starts an attempt on **every** matching edge. Use
  `$rose(req)` only if the specification calls for a rising transition. An edge
  in the consequent of a level trigger (`req |=> $rose(ack)`) fails when `req`
  holds two cycles: the second attempt needs a second edge
  (`EDGE_AFTER_LEVEL_TRIGGER`). Trigger on the event or check the level.
- "Hold until accepted" is `stability` with `cycles: 1` re-armed by the stall
  (row above), not `cycles: N`: a fixed N fails a legal transfer accepted
  sooner, whose data may change right after. Say whether the accepting edge
  is included (it is, with this form); the spec decides.
- Decide from the spec whether an output is **registered** (visible one edge
  after its cause: `next`) or **combinational** (visible in the same cycle:
  `always` with `when`). The two differ by exactly the cycle a reviewer is least
  likely to notice. When a check fails, change its timing only if the spec
  supports the new timing; shifting a cycle to make it pass hides the bug.
- A single `ack` can satisfy overlapping response windows. If transactions
  require distinct or ID-matched responses, capture that requirement separately.
- Use a finite window only for a specified or derived deadline. Document the
  derivation. A deadline is a safety property: a finite trace can break it.
  "Eventually" is liveness: no finite trace breaks it and no bounded run proves
  it. An unbounded eventual response such as `req |-> strong(##[1:$] ack)`
  needs a liveness-capable flow. Record the limitation if the contract cannot
  express it. A finite proof depth supplies no protocol deadline.
- Write the boolean operators `&&`, `||` and `!`. In SVA `and`, `or` and
  `not` combine properties and sequences, not booleans (`EXPR_OPERATOR`).

## Clock, reset and sampled history

- Use the specified edge, clock domain and reset polarity. `disable iff (!rst_n)`
  asynchronously aborts active attempts when active-low reset asserts. Use it
  when reset cancels the obligation. Confirm the intended behavior for a
  synchronous reset, a reset pulse between edges, or an obligation spanning reset.
- A condition that requires reset active (`!rst_n && ...`) in a property
  disabled by reset is never evaluated (`PROP_RESET_DISABLED`).
- For a reset-value check, keep reset in the antecedent and check the value at
  the specified edge. The contract's `reset_value` checks the value sampled
  **while reset is active**. For a next-edge reset effect, model that timing
  explicitly and ensure reset does not disable the check.
- `$past` reads sampled history in the property's clock domain. `$stable`
  compares consecutive samples of the whole expression. Use `$rose` and
  `$fell` on one-bit controls or an explicitly selected bit. In the contract
  write `prev`, `stable`, `rose` and `fell`. Its history depth is one sample.
  For a native `$past(data, 2)` check, establish two valid prior samples when
  the requirement needs post-reset history. A reset disable alone cannot
  establish those samples. The renderer guards history-dependent triggers in
  reset-disabled properties until the preceding edge sampled reset inactive.
  Check whether the specification also requires a transfer on the first edge
  after release.

## Review the rendered result

1. Walk one legal trace and one failing trace. For the example above, with a
   single request at edge 10, an acknowledgment at 12 or 14 satisfies the
   check. An acknowledgment only at 15 is late. If reset asserts at 13, the
   pending attempt is aborted. Also check back-to-back triggers and the first
   eligible sample after reset.
2. Check the trigger cover under the assertion's assumptions. An unreachable
   trigger gives an implication a vacuous pass. The renderer adds an `ACT-*`
   activation cover for every trigger/guard, and a pass whose activation is not
   reached becomes `VACUOUS_PASS`. The cover asks for the trigger at least W
   cycles before the bound (1 for `next`, `max_delay` for `response`, `cycles`
   for `stability`): an attempt started later is cut off by the bound and
   cannot fail, so it is no evidence. Review reset release, assumption
   ownership and search depth before interpreting that result.
3. Use the target's ports and resolved parameter values. Internal state is an
   error (`EXPR_INTERNAL_SIGNAL`): the checks see only the target's ports (for a
   target checked inside its clocked parent: the module's ports and the parent's
   inputs, sampled on the parent's corresponding clock). Change the source
   contract and rerun `fv.py render` for a property edit. An unresolved
   parameter in a checker or monitor is a generation error.
4. Compile `fv_sva_checker.sv` with the matching DUT configuration when
   checking native SVA. Yosys uses the generated monitor and wrapper instead.
   Preserve one history register per distinct sampled argument, the initial
   `fv_start = 0` and the monitor's reset and history-valid gates.
