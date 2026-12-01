# Contract rules

In the spec-analysis flow each target's contract is generated from
`spec_analysis.json`; rules 1-4 apply to the legacy flow (`init
--legacy-extraction`), rules 5-12 to both.

1. The contract is `formal/schemas/formal_contract.json`, the only file that
   turns extracted requirements into properties.
2. Every requirement from `formal/spec/requirements.json` appears exactly once,
   with one disposition: `formalized`, `partially_formalized`, `assumption`,
   `not_formalizable` or `out_of_scope`.
3. `formalized` and `partially_formalized` need at least one `assert` (or a
   `cover` for a pure reachability requirement). `assumption` needs an `assume`.
   `partially_formalized` needs a `limitations` sentence.
4. A non-clear requirement cannot be `formalized`. Do not answer or guess it.
   Until its owner resolves it, use `partially_formalized`, `assumption`,
   `not_formalizable` or `out_of_scope` with a reason; the handoff reports it.
5. **Demonstrate every feature.** Each Mandatory feature needs assertions for
   its clear behavioural requirements, plus at least one explicit cover of
   the feature's main scenario. The renderer adds activation covers for
   triggers; they do not replace the feature cover.
6. Every property cites one requirement and quotes evidence. Expressions use
   top-level ports (preferred) or observable internal state (warning
   `EXPR_INTERNAL_SIGNAL`), resolved integer parameters, and the functions
   `prev`, `rose`, `fell`, `stable`, `onehot`, `onehot0`. History functions take
   ports only.
7. Property kinds: `always`, `next`, `response`, `stability`, `reset_value`,
   `cover`. Roles: `assert`, `assume`, `cover`.
8. `response` needs integer delays with `1 <= min <= max <= 64` and a recorded
   bound source. `stability` needs `cycles >= 1`.
9. `reset_value` uses no history function. With an async reset it is checked while reset
   is active; with a sync reset, on the edge after a sampled reset cycle.
   `scope.reset_plan` defaults to `free` (reset may re-assert after the initial
   sequence); `initial_only` needs a reason.
10. `scope.configuration` lists every top-level parameter at its resolved value.
11. Environment restrictions are `assume`, never `assert`. Never assume a DUT
    output or the behaviour being proved. Never weaken an assertion to make it
    pass.
12. Multi-domain designs: `design.clocks`/`design.resets` match `design.json`;
    every property names its `domain`; cross-domain handshakes are `response`
    with `response_domain`, counted in destination edges. Every domain with
    state has an assertion, and every synchronized crossing whose behaviour the
    spec states has a cross-domain property.
