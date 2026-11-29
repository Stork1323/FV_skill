# formal-sva reference

SKILL.md has the agent workflow and the hard rules. This file has the reference
tables. If this file and the code disagree, the code constants win
(`fv_tools.DEFAULT_BACKEND`, `fv_run.STATUS_REASONS`, `fv_coverage.VERDICTS`,
`fv_review` codes). Report the disagreement as a skill bug.

## spec_analysis.json (the LLM-authored file)

Authoring instructions are in `prompts/analyze.md`. `fv.py analyze` validates
the file, builds `formal/targets/<id>/` per target and writes the two reports.

| Key | Content |
|---|---|
| `targets[]` | `{id, module, parameters, clock, reset, clocks?, resets?, models[], depth?, reset_plan?, not_proven?, description}`; one engine project per target |
| `items[]` | `{id, kind, spec_ids[], feature, source, quote, statement, verdict, reason_class, reason, missing[], target, properties[], covered_by[], findings[]}` |

Validation codes:

| Code | Meaning |
|---|---|
| `INVENTORY` | an ID-defined spec point is not in any item's `spec_ids` |
| `QUOTE` / `SOURCE` | the quote is not verbatim inside the cited lines |
| `VERDICT` / `REASON` / `REASON_CLASS` | missing or invalid classification |
| `MISSING` | a partial or not-formalizable item does not say what is missing, from whom, and the recommendation |
| `PROPERTIES` / `COVERED_BY` | formalizable items need properties or `covered_by`; not-formalizable items have none |
| `PROPERTY_TARGET` / `TARGET` | an unknown target, or a module not in the RTL |
| `BLACKBOX` | the target instantiates modules with no RTL; add models to `rtl.sources` or `formal.allow_blackboxes` |
| `FINDING` | a malformed findings entry |

Contract-validator errors of each generated target project are reported per target.

`reason_class` is one of:
* `behavioral`
* `structural`
* `elaboration_parameter`
* `software_process`
* `integration`
* `performance_physical`
* `cdc_metastability`
* `liveness_unbounded`
* `missing_information`
* `ambiguous`
* `needs_model`
* `not_observable`
* `out_of_scope`

Commands:

| Command | Purpose |
|---|---|
| `fv.py analyze --design D` | validate the analysis, build the targets, write the reports |
| `fv.py analyze --design D --run [--backend B] [--jobs N]` | also run a pre-review formal run per target (results in both reports; never signoff evidence) |
| `fv.py analyze --design D --scaffold [--force]` | rewrite the skeleton (`init` does this) |
| `fv.py approve-sva --design D --reviewer NAME [--confirm <digest12>]` | human approval of the project SVA catalog (covers every target). In a terminal it asks you to type the digest prefix; without one (IDE run button, pipe) it prints the digest and the exact `--confirm` command to run after review |
| `fv.py all --design D` | ordered run of every target after approval; reports updated |

## Spec models

Contract key `models` (also `targets[].models` in the analysis):

```json
{"name": "m_period", "width": 32, "reset_value": "0",
 "next": "(o_update && i_commit) ? i_shadow : m_period",
 "description": "active PERIOD per spec", "domain": "a"}
```

A model is a register updated on every edge of its clock. It holds
`reset_value` while reset is active; otherwise it loads `next`, which may read
ports, parameters, other models and `prev/rose/fell/stable`. Properties use
models like signals. They are rendered into the native SVA checker and into
every monitor that uses them.

Validator codes:
* `MODEL_SCHEMA`, `MODEL_NAME`, `MODEL_WIDTH`, `MODEL_NEXT`,
  `MODEL_RESET_VALUE`: a malformed model;
* `MODEL_SIGNAL`: `next` reads an unknown signal;
* `MODEL_DOMAIN`, `MODEL_DOMAIN_REQUIRED`: a missing or mismatched clock domain;
* `EXPR_MODEL` (info): marks a property that relies on a model.

On Q3AFORMAL, model initial values are not used, so "DUT matches model"
invariants end as BMC_PASS (bounded from reset) rather than PROVEN.

## design.json

`fv.py init` writes this file and infers top/clock/reset from the elaborated RTL:

```json
{
  "schema_version": "1.0",
  "name": "counter",
  "top": "counter",
  "spec": {"structured": "schemas/structured_spec.json",
           "config": "schemas/final_config.json",
           "markdown": "<path-to-hardware-description-spec>"},
  "rtl": {"filelist": "src/rtl/filelist.f"},
  "clock": {"signal": "i_clk", "edge": "posedge"},
  "reset": {"signal": "i_rst_n", "active": "low", "kind": "async", "cycles": 2},
  "parameters": {"WIDTH": 4},
  "formal": {"backend": "auto", "depth": 20, "timeout_s": 300, "jobs": 1,
             "induction": true, "reset_cycles": 2}
}
```

* `clocks` / `resets` (multi-domain designs; `init` infers them from the netlist):
  ```json
  "clocks": [{"name": "clk_a", "signal": "clk_a", "edge": "posedge", "domain": "a"},
             {"name": "clk_b", "signal": "clk_b", "edge": "posedge", "domain": "b"},
             {"name": "clk_b2", "source": "clk_b", "divide_by": 2, "domain": "b2"}],
  "resets": [{"name": "rst_a", "signal": "rst_a_n", "active": "low", "kind": "async",
              "cycles": 2, "clock": "clk_a", "domain": "a"},
             {"name": "rst_b", "signal": "rst_b", "active": "high", "kind": "sync",
              "cycles": 2, "clock": "clk_b", "domain": "b"}]
  ```
  Reset sequencing: `"release_after": ["rst_b"]` on `rst_a` keeps `rst_a` active
  until `rst_b` has finished its initial phase. `rst_a` is then released on an
  edge of its own clock. Without it, every domain leaves reset independently,
  which is how the reset-ordering bugs in `examples/cdc_handshake` are found.
  Validator code: `DESIGN_RESET_ORDER` (unknown name, self-reference or cycle).
  `clock`/`reset` remain the primary (default) domain. Each reset names its
  `clock`. A clock with `source` + `divide_by` N is a divided synchronous clock:
  it rises once every N source rising edges and is generated, not free. All
  other clocks are asynchronous to each other.
* `formal.backend: "auto"` uses the `default` in `formal/tools.json`, which is
  `q3aformal`. Any other value is an explicit choice and is always honoured.
* `parameters` must match the elaborated interface and the contract's
  `scope.configuration`.
* `depth` must be large enough to reach every trigger. An auto activation cover
  that is not reached within the depth leaves the assertion `activation:
  UNCHECKED`, which blocks signoff.
* `output_dir` (optional; set by `init --out-dir`) receives every generated artifact:
  * reports, targets, build, results, state, rules and the generated schemas;
  * the generated spec inventory (`spec_points.md`, `rtl_modules.json`).

  Authored inputs (`design.json`, `tools.json`, `spec_analysis.json`, approvals,
  answers, baseline) stay in the project. Without `output_dir`, outputs go next to
  `design.json`. `init` puts the project in the current directory when
  `--project` is not given.
* `paths` may override any default output path.

## RTL frontend

The RTL frontend reads the RTL: the design interface (`prepare`), the module
inventory and black boxes (`init`, `analyze`), and the clock/reset/CDC analysis.
**Q3AFORMAL is the default**; Yosys is the alternative.

Selection: `FV_FRONTEND` (environment), then `design.json formal.frontend`, then
`tools.json frontend` (default `"q3aformal"`). `init --frontend yosys` writes
`formal.frontend`. A missing Q3AFORMAL is a user decision (exit 3: install it,
or read the RTL with Yosys). The skill never switches on its own.

With Q3AFORMAL the frontend uses:

| Q3AFORMAL command | Gives |
|---|---|
| `--elaborate-project` | parameters, top ports with exact widths, signals, the instance hierarchy with resolved connections, selected generate branches |
| `--preprocess-project` | the macro-expanded token stream, read by a structural dataflow pass (procedural blocks, continuous assignments) stitched through the hierarchy |
| `dev-check-events` (event-mask profile) | the event schedule: every state element with its clock domain and async reset; it cross-checks the dataflow pass (`AGREES`, `DISAGREES`, `NOT_COMPARED` or `SKIPPED` with the reason) |

Details:

* Sources are copied, never modified, to `formal/build/frontend/<hash>/`
  (Q3AFORMAL manifests take project-relative paths). Only the defines of the
  design are applied; Yosys also defined `SYNTHESIS` implicitly.
* A module with no RTL is elaborated against a generated stub (inputs only,
  widths from Q3AFORMAL's diagnostics) and reported as a black box; `analyze`
  still refuses a target that contains one.
* Parameter-constant selections (`assign clk = P ? a : b`, generate `if`/`for`)
  are resolved as elaboration resolves them. Unpacked arrays without a reset are
  memories; registers that reach no output are dropped (as Yosys `opt_clean`).
* The dataflow pass works per signal, not per bit, and does not propagate
  constants, so it can list a few more crossings than a bit-level netlist.
  Clocks, resets and crossing classes agree with the Yosys frontend on the
  bundled examples and the Timer IP.
* When Q3AFORMAL cannot lower the whole design (for example a loop-size limit),
  the cross-check is `SKIPPED` with the tool message; the dataflow result stands.

`formal/reports/cdc.md` names the frontend and the cross-check result.
`tools.json backends.q3aformal.frontend_cross_check: false` disables the
cross-check.

## tools.json and backend selection

The selection order is: `--backend` on the CLI, then `design.json formal.backend`,
then the `default` in `tools.json` (`q3aformal`). The skill **never falls back to
another backend on its own**.

```json
{
  "schema_version": "1.0",
  "default": "q3aformal",
  "frontend": "q3aformal",
  "backends": {
    "q3aformal": {"kind": "q3aformal", "executable": "q3aformal-sourcecheck",
                  "engine": "pdr", "profile": "Q3A-P0-R0.9.1", "timeout_s": 300,
                  "search_paths": ["~/.local/opt/q3aformal/prototype/bin"]},
    "symbiyosys": {"kind": "symbiyosys", "executable": "sby", "engine": "smtbmc", "timeout_s": 300},
    "yosys": {"kind": "yosys", "executable": "yosys", "timeout_s": 300},
    "vc_formal": {"kind": "command", "enabled": false, "executable": "vc_fv",
                  "command": [], "script_template": "", "script_extension": ".tcl",
                  "result_pattern": "^(?:RESULT|STATUS)\\s*[:=]\\s*(?P<status>PROVEN|PASS|FAIL|ERROR|TIMEOUT)\\b",
                  "status_map": {"PROVEN": "PROVEN", "PASS": "BMC_PASS", "FAIL": "FAIL",
                                 "ERROR": "ERROR", "TIMEOUT": "TIMEOUT"}}
  }
}
```

The Q3AFORMAL executable is looked up in this order: the configured
`executable`, then `q3aformal-sourcecheck` or `q3aformal` on `PATH`, then
`search_paths`, then `$Q3AFORMAL_HOME/bin`.

**Backend unavailable.** `run`, `all`, `regress --run` and `doctor` exit with code
**3** and print `BACKEND_UNAVAILABLE: ...` followed by a numbered list of options:

1. install Q3AFORMAL;
2. switch to SymbiYosys or Yosys with `--backend`;
3. configure a commercial `command` backend.

The same decision is written to `formal/reports/backend_decision.json`. The
agent must ask the user which option to take.

A commercial backend is trusted only after its `result_pattern` has been checked
against a known PASS log and a known FAIL log. A log with no recognised result
line is `ERROR`.

Optional q3aformal keys:

| Key | Purpose |
|---|---|
| `profile_auto` | default `true` |
| `reset_model` | `monotonic` (default) or `free` |
| `reset_window` | search window after reset for covers and witnesses |
| `pdr_max_depth` | at most 128 |
| `max_queries` | query budget |
| `induction_k` | k for the induction engine |
| `bounded_fallback` | default `true`: an inconclusive PDR is followed by a bounded check, which can give `BMC_PASS` |

Multi-domain designs on Q3AFORMAL:
* Each reset's prefix is counted in its own clock, and `release_after` is honoured.
* Cross-domain responses are encoded with per-clock oracle logic.
* Derived clocks give `UNSUPPORTED_CONSTRUCT`.
* `event_bmc_frames` (default 16) caps the reset-rooted bounded re-check.

Every PROVEN is re-checked with `verify-pdr` (or the event-proof verifier), and
a rejected check is `ERROR`. Real traces are written to
`formal/build/q3aformal/<property>/trace.vcd`.

Q3AFORMAL profiles: the baseline `Q3A-P0-R0.9.1` is two-valued and
single-clock. The adapter selects the development profile or flags that a
design needs (async reset, `disable iff`, sampled-value functions). It records
the profile and the reason in each result, and reports
`UNSUPPORTED_CONSTRUCT` with the tool's `file:line` when the installed build
cannot support the design.

## Requirement extraction format

```markdown
### REQ-001 -- Reset value

- **Feature:** F01
- **Category:** reset
- **Statement:** While i_rst_n is low, q shall be 4'b0000.
- **Source:** L37
- **Evidence:** "While `i_rst_n` is low, `q` shall be `4'b0000`."
- **Clarity:** clear
- **Proposed property:** reset_value
- **Owner:** spec_agent
- **Blocking:** no
```

| Field | Values |
|---|---|
| `Source` | `L12` or `L12-L18`, counted in the spec Markdown named in the front matter (`spec:`) |
| `Clarity` | `clear`, `ambiguous`, `incomplete`, `conflicting`, `missing_info`, `untestable` |
| `Owner` | `spec_agent` (spec-generation skill), `spec_engineer`, `architecture_engineer`, `rtl_agent` (RTL-generation skill), `verification_engineer` |
| `Proposed property` | `always`, `next`, `response`, `stability`, `reset_value`, `cover`, `assume`, `static`, `unknown` |

A non-clear requirement must have `Question`, `Owner` and `Blocking`.

### answers.json

Answers come from a human or from the spec/RTL skill, never from formal-sva:

```json
{"schema_version": "1.0",
 "answers": {"Q-REQ-002-01": {
   "status": "answered",
   "answer": "The counter is free-running; no pause input exists.",
   "answered_by": "<human name or spec/RTL skill id>",
   "question_sha256": "<from questions.json>",
   "spec_sha256": "<from questions.json inputs.spec_sha256>",
   "answered_at": "2026-01-01T00:00:00+00:00"}}}
```

An answer is rejected, and the question stays open, when any of these hold:

* the `answer` text is empty;
* `answered_by` is missing or names the verification agent;
* `question_sha256` does not match the question's current text;
* `spec_sha256` names an older spec revision.

## Contract

### Dispositions

| Disposition | Meaning |
|---|---|
| `formalized` | The properties cover the whole observable requirement. Requires `clarity: clear`. |
| `partially_formalized` | Some of the behaviour is checked; `limitations` (at least 20 characters) names what is not. |
| `assumption` | An environment rule, encoded as `role: "assume"` properties. |
| `not_formalizable` | Real, but not a temporal property (for example width or single-clock structure). A reason is required. |
| `out_of_scope` | Deliberately excluded. A reason is required, and the exclusion appears in the handoff. |

### Property kinds

| Kind | Fields | Meaning |
|---|---|---|
| `always` | `expr`, optional `when` | `when \|-> expr` on every non-reset cycle |
| `next` | `trigger`, `expr`, optional `when` | trigger at *t* gives expr at *t+1* |
| `response` | `trigger`, `response`, `min_delay`, `max_delay` (1..64) | response in `[t+min, t+max]` |
| `stability` | `trigger`, `signal`, `cycles` | `signal` stable for `cycles` edges after trigger |
| `reset_value` | `expr` | `expr` holds while reset is active |
| `cover` | `expr`, optional `when` | reachability; `role: "cover"` only |

Roles are `assert`, `assume` and `cover`. Severity is `error` (the default for
assertions), `warning` or `info`.

These optional fields are validated and carried into the results:

| Field | Purpose |
|---|---|
| `intent` | `{antecedent, consequent, delay{min,max}, sampling{signal,edge}, reset_policy, bound_source, bound_justification}`: the reviewer-facing meaning of the property, checked against the kind fields |
| `delay_source` | where a response bound comes from (`spec`, `interface`, `project`, `engineering_decision`) |
| `proof` | `{method, helpers, soundness, backend, notes}` (methods include `induction`, `helper_invariants`, `decomposition`, `abstraction`) |
| `induction_helpers` | ids of helper invariant properties used to make a proof inductive |
| `obligation` / requirement `obligations` | `safety`, `reachability`, `bounded_response`, `environment`, `structural`, `liveness` (unbounded liveness cannot be `formalized`) |
| `configurations` / `scope.configurations` | the parameter sets the property or contract applies to |
| `scope.reset_plan` | `free` (default: reset is a free input after the initial sequence) or `initial_only` (reset once, then held inactive; must be justified) |
| `auxiliary` | auxiliary modelling code declarations (reviewed like properties) |

### Clock domains in properties

| Field | Meaning |
|---|---|
| `domain` (or `clock` [+ `reset`]) | The sampling clock and disabling reset. Required on every property when more than one clock is declared (`PROP_DOMAIN_REQUIRED`). |
| `response_domain` (or `response_clock` [+ `response_reset`]) | `response` only: a cross-domain response. The trigger is sampled at source edge *t*; the response must be sampled true at destination edge *n* with `min_delay <= n <= max_delay`, counting destination edges strictly after *t*. A reset in either domain disables it. |

The rendered SVA for a cross-domain response is
`@(posedge SRC) disable iff (src_rst || dst_rst) trigger |=> @(posedge DST) ##[min-1:max-1] response`.
The SymbiYosys monitor checks every attempt with a nondeterministic single-attempt
oracle.

Validator codes:

| Code | Kind | Meaning |
|---|---|---|
| `DESIGN_RESET_CLOCK` | error | A reset's `clock` is not a declared clock. |
| `DESIGN_DOMAINS_MISMATCH` | error | The contract's clocks/resets differ from `design.json`/the bundle. |
| `EXPR_CROSS_DOMAIN` | warning | The property samples a port driven by another domain. |

### Expression subset

```
signals     top-level ports (preferred); internal design state such as a CSR, counter, FIFO
            or FSM register is accepted with warning EXPR_INTERNAL_SIGNAL when the selected
            backend can observe it in the flattened top
constants   4'd15, 8'hFF, '0, '1, parameters (resolved at render time)
operators   ! ~ & | ^ && || == != === !== < <= > >= << >> + - * / % ?:
functions   prev(x) rose(x) fell(x) stable(x) onehot(x) onehot0(x)
```

History functions take only a port, or a constant slice of a port. They cannot
be nested and are not allowed in `reset_value`. X/Z literals, `$past`, `|->`,
`|=>`, `##` and repetition are rejected.

## Statuses

| Status | Meaning |
|---|---|
| `PROVEN` | Unbounded proof (induction/PDR) under the recorded assumptions and configuration. |
| `BMC_PASS` | No counterexample up to the bound. **Not** a proof. |
| `VACUOUS_PASS` | The assertion did not fail, but its trigger/guard is unreachable, so it checked nothing. **Blocking.** |
| `COVERED` | A witness reaches the cover within the depth. |
| `NOT_REACHED_WITHIN_BOUND` | No witness within the depth. This is not proof that the cover is unreachable. |
| `PROVEN_UNREACHABLE` | The backend proved the cover unreachable. |
| `ASSUMED` | The assumption is satisfiable and active. |
| `VACUOUS` | The assumption is never active or is unsatisfiable. **Blocking for any severity.** |
| `FAIL` | Counterexample found. |
| `ERROR` | Tool or harness failure, unsupported construct, or an unrecognised log line. |
| `TIMEOUT` | The time or bound budget was exhausted. |

### Activation (non-vacuity)

Each assertion with a `trigger` or `when` gets an auto activation cover,
`ACT-<REQ>-NN`, unless an explicit cover with the same condition exists. The
assertion's `activation.status` is one of:

| Activation | Meaning |
|---|---|
| `WITNESSED` | the trigger is reachable, so the pass means something |
| `UNCONDITIONAL` | no trigger; the assertion is checked on every cycle |
| `UNREACHABLE` | the trigger is proven unreachable, or a bounded pass never saw it; the assertion becomes `VACUOUS_PASS` |
| `UNCHECKED` | no witness, or the witness was not reached within the depth; blocks signoff |

## Feature correctness

Written to `formal/reports/feature_correctness.{json,md}`. The verdicts are
listed worst first:

| Verdict | Meaning | Blocking for Mandatory |
|---|---|---|
| `FAILING` | a check failed, errored, timed out, or passed vacuously | yes |
| `BLOCKED_BY_QUESTION` | ambiguity must be resolved by the spec/RTL owner before the feature can be checked | yes |
| `NOT_CHECKED` | no assertion checks the feature | yes |
| `NOT_EXERCISED` | no witness shows the feature ever happens | yes |
| `PARTIAL` | some clauses are unformalized, activation is unchecked, or a question is open | no (warning) |
| `BOUNDED` | everything passes, but some checks only to the bound | no (strict closure blocks) |
| `DEMONSTRATED` | every requirement formalized, every assertion proven and activated, at least one witness | - |

Before any proof runs, the pipeline also fails with `FEATURE_NOT_CHECKED` when a
Mandatory feature has a clear temporal requirement but no assertion.

## Clock domains and CDC report

`formal/reports/cdc.{json,md}` (also `formal/schemas/domains.json`) lists
clocks, resets, port domains and crossings, read by the RTL frontend (see
[RTL frontend](#rtl-frontend)). Crossing classes:

| Class | Severity | Meaning |
|---|---|---|
| `two_flop_sync` | info | A single bit captured directly by a flop whose only loads are same-domain flops |
| `handshake_data` | info | A data bus captured under an enable from a synchronized control. The source must hold the data stable; check it with a cross-domain property |
| `multi_bit_sync` | warning | A bus through flop synchronizers. Bits can arrive in different cycles; needs gray code or a handshake |
| `async_reset_crossing` | warning | An async reset driven by another domain's flop (RDC) |
| `logic_before_sync` | error | Combinational logic of source bits before the synchronizer (glitch hazard) |
| `unsynchronized` | error | A captured value used directly by logic |

Before the run, `DOMAIN_NOT_CHECKED` (a domain with flops but no assertion) and
`CDC_CROSSING_UNCHECKED` (a crossing with no cross-domain property) are reported
as contract gaps. After the run, `feature_correctness.md` has a "Clock domains"
table. A domain that is `NOT_CHECKED` or `NOT_EXERCISED` blocks signoff (the
exception id is `domain:<name>`).

## Review codes

| Code | Severity | Meaning |
|---|---|---|
| `CONSTRAINT_UNSAT` | error | An assumption is `VACUOUS`. |
| `ASSERTION_VACUOUS` | error | An assertion passed with an unreachable trigger. |
| `FEATURE_NOT_DEMONSTRATED` | error/warning | A feature is not `DEMONSTRATED`. This is an error for a blocking verdict on a Mandatory feature. |
| `PROPERTY_TAUTOLOGY` | error | An `always` assertion is constantly true. |
| `SVA_PARAM_LEFTOVER` / `SVA_TEMPORAL_LEAK` | error | A generation defect. |
| `REQ_UNCLEAR_FORMALIZED` | error | A non-clear requirement is marked `formalized`. |
| `TRIGGER_UNCOVERED` / `GUARD_UNCOVERED` | warning | No witness shows the trigger or guard is reached. |
| `COVER_UNREACHABLE` | warning | A cover was not reached within the depth. |
| `CONSTRAINT_UNGUARDED` / `CONSTRAINT_CONSTANT` | warning | An assumption applies every cycle, or is a constant. |
| `PROPERTY_CONSTANT` / `PROPERTY_DUPLICATE` | warning | A property field is constant, or two properties are identical. |
| `COVERAGE_NONE` / `COVERAGE_NO_COVER` | warning | Covers are missing. |
| `BOUNDED_ONLY` | info | No assertion is proven by induction. |

## Reports

| Artifact | Purpose |
|---|---|
| `formal/reports/questions.{json,md}` | Clarification questions, by owner |
| `formal/reports/handoff.{json,md}` | Every item formal-sva must not resolve, routed to the spec, RTL or verification owner |
| `formal/reports/feature_correctness.{json,md}` | Per-feature verdict |
| `formal/reports/sva_catalog.{json,md}` | The human review of the generated SVA (before the run) |
| `formal/results/formal_results.json`, `formal/reports/report.{json,md}`, `junit.xml` | Results |
| `formal/reports/sva_review.{json,md}` | SVA and constraint review |
| `formal/reports/regression.{json,md}`, `regression-junit.xml` | Baseline comparison |
| `formal/reports/backend_decision.json` | Present only while the selected backend is unavailable |
| `formal/reports/waveforms/` | Per-property VCD/GTKW. Synthetic VCDs carry a `SYNTHETIC` header and title. |

## Regression

```bash
fv.py regress --design ...                       # compare the last results with the baseline
fv.py regress --design ... --run                 # run first, then compare
fv.py regress --design ... --update              # refused after a failure, a failing comparison or review errors
fv.py regress --suite examples/regression_suite.json --run --out reports/suite
```

Items are classified as `UNCHANGED`, `REGRESSION`, `IMPROVEMENT`, `NEW`,
`REMOVED` or `CHANGED`. `PROVEN -> BMC_PASS` and anything that becomes
`VACUOUS_PASS` count as regressions. A change of effective depth, backend or
engine counts as `CHANGED`.

## Commands

| Command | Purpose |
|---|---|
| `init --project DIR [--top T] [--spec P] [--rtl P]` | Create `design.json`, `tools.json`, `rules/` and the extraction scaffold |
| `extract --design F [--update-spec-hash]` | Parse `requirements.md`; write `requirements.json` and the questions |
| `questions --design F` | Rebuild the questions |
| `handoff --design F` | Rebuild the handoff report (exit 1 while items are open) |
| `prepare --design F` | Rebuild the bundle and interface |
| `validate --design F [--strict] [--json]` | Validate the contract |
| `render --design F` / `catalog --design F` | Render the SVA and monitors, and the review catalog |
| `approve-sva --design F --reviewer NAME [--confirm DIGEST12] [--print-digest]` | **Human only.** Record the SVA review |
| `run --design F [--property ID] [--backend NAME]` | Run, then write the results, report, review and handoff |
| `review` / `report` / `regress` / `rules` / `tools` / `status` | See `--help` |
| `all` / `pipeline --design F [--update-baseline]` | The ordered flow |
| `doctor [--design F] [--backend NAME]` | Toolchain, backend availability and pipeline state |

Exit codes: `0` success; `1` verification, review, regression or signoff
failure; `2` usage or setup error; `3` backend unavailable (user decision
required).

## Troubleshooting

| Symptom | Check |
|---|---|
| Exit 3 `BACKEND_UNAVAILABLE` | Ask the user: install Q3AFORMAL, or pick `--backend symbiyosys`, `yosys` or a configured commercial tool. |
| `UNSUPPORTED_CONSTRUCT` (q3aformal) | Read the tool's `file:line`; the installed profile cannot model the construct. Ask the user whether to switch backend. |
| `VACUOUS_PASS` / `ASSERTION_VACUOUS` | Over-constrained assumptions, a reset held too long, or a scenario the RTL never produces. Do not weaken the assertion. |
| `activation: UNCHECKED` | Raise `formal.depth` (or the property `depth`) until the `ACT-*` cover is reached. |
| `FEATURE_NOT_CHECKED` | Formalize the feature's clear temporal requirements, or report why they cannot be checked. |
| Blocking question | Hand `formal/reports/handoff.md` to the owner; do not answer it. |
| Extraction error | Check the fields; evidence must be verbatim and inside the cited `Source` lines. |
| `BMC_PASS` but not `PROVEN` | Add helper invariants (`induction_helpers`) or document the property in `scope.not_proven`. |
| Commercial result unrecognised | Test `result_pattern` against known PASS and FAIL logs. |
