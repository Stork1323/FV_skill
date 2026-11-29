# Contract rules

1. The contract is `formal/schemas/formal_contract.json` and is the only file
   that turns extracted requirements into properties.
2. Every requirement from `formal/spec/requirements.json` appears exactly once
   in `requirements` with one disposition:
   `formalized`, `partially_formalized`, `assumption`, `not_formalizable` or
   `out_of_scope`.
3. `formalized` and `partially_formalized` need at least one `assert` or
   `cover` property. `assumption` needs an `assume` property.
   `partially_formalized` needs a `limitations` sentence.
4. A non-clear requirement cannot be `formalized`; resolve its question, or
   use `partially_formalized`, `assumption`, `not_formalizable` or
   `out_of_scope` with a reason and an explicit limitation.
5. Every property cites one requirement, quotes evidence, and uses observable design signals
   (top-level ports and/or internal design state such as CSR/counter/FIFO/FSM when needed),
   resolved integer parameters, and the functions `prev`, `rose`, `fell`, `stable`, `onehot`, `onehot0`.
6. Property kinds: `always`, `next`, `response`, `stability`, `reset_value`,
   `cover`. Roles: `assert`, `assume`, `cover`.
7. `response` needs integer `min_delay` and `max_delay` with
   `1 <= min <= max <= 64`. `stability` needs `cycles >= 1`.
8. A `reset_value` property is checked only while reset is active and must not
   use history functions or `disable_reset`.
9. `scope.configuration` must list every top-level parameter at its resolved
   value.
10. Do not encode environment restrictions as assertions; use `assume` and
    say why in the requirement reason.
