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
| `targets[]` | `{id, module, parameters, clock, reset, clocks?, resets?, context?, models[], depth?, required_depth?, required_depth_reason?, reset_plan?, not_proven?, description}`; one engine project per target. Without `clock` and `reset` (or with `context`) the target is checked inside its clocked parent: see [Targets without a clock of their own](#targets-without-a-clock-of-their-own) |
| `items[]` | `{id, kind, spec_ids[], feature, source?, quote?, statement, verdict, reason_class, reason, missing[], target, properties[], covered_by[], findings[]}` |

Evidence: for ID-defined points `source`/`quote` are pre-filled by the scaffold from the
inventory, and derived from it when omitted; write them only for statements without an ID.
One item may group several IDs (`spec_ids: [...]`) that share a verdict and reason — for
example every physical/timing-closure requirement in one `not_formalizable` item.
Properties may carry `required_depth` (see [Bounds](#bounds-required_depth-bounded-results)).

Validation codes:

| Code | Meaning |
|---|---|
| `INVENTORY` | an ID-defined spec point is not in any item's `spec_ids` |
| `QUOTE` / `SOURCE` | the quote is not verbatim inside the cited lines |
| `VERDICT` / `REASON` / `REASON_CLASS` | missing or invalid classification |
| `MISSING` | a partial or not-formalizable item does not say what is missing, from whom, and the recommendation |
| `PROPERTIES` / `COVERED_BY` | formalizable items need properties or `covered_by`; not-formalizable items have none |
| `PROPERTY_TARGET` / `TARGET` | an unknown target, or a module not in the RTL |
| `PROPERTY_DUPLICATE` | two properties of one target check the same thing: same role, clock, reset handling and timing, and logically equivalent conditions (`!a \|\| b` is `a \|-> b`; operand order, redundant parentheses, `x == 1'b0` versus `!x` do not matter). Keep one and list it in the other item's `covered_by` |
| `PROPERTY_IMPLIED` | warning: an `always` property is implied by another one on the same target (whenever the stronger holds, it holds). Keep it only if its spec point needs a failure of its own; otherwise cite the stronger one in `covered_by` |
| `PROPERTY_OVERLAP_SKIPPED` | warning: the duplicate/implied-property check of one target ran past its time budget (30 s) and was stopped; duplicates on that target may be unreported. One-bit `^` chains (CRC, parity) are compared as parity and do not cause this |
| `BLACKBOX` | the target instantiates modules with no RTL; add models to `rtl.sources` or `formal.allow_blackboxes` |
| `TARGET_CONTEXT` | a target checked inside its parent cannot be placed: the module has several instances (name `context.instance`), touches registers of several parent clocks (name `clock`), has no clocked ancestor, sets `parameters`, or the parent's source cannot be copied (instance in a generate loop, positional connections) |
| `FINDING` | a malformed findings entry |
| `REQUIRED_DEPTH` | `required_depth` is not a positive integer, has no reason, or exceeds the target `depth` (warning) |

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
| `fv.py analyze --design D --run [--backend B] [--jobs N] [--target ID]` | also run a pre-review formal run per target (or only the named targets; the others keep their last results). Results are in the reports, never signoff evidence. The exit status reflects validation only: a FAIL in the preview still exits 0, so read `summary.md` |
| `fv.py analyze --design D --scaffold [--force]` | rewrite the skeleton (`init` does this; `--force` discards the analysis) |
| `fv.py analyze --design D --refresh-inventory` | re-read the spec and RTL into `spec_points.md` / `rtl_modules.json` after a change to `rtl.defines`/`rtl.sources` or the spec; the analysis is kept |
| `fv.py approve-sva --design D --reviewer NAME [--confirm <digest12>]` | human approval of the project SVA catalog (covers every target). In a terminal it asks you to type the digest prefix; without one (IDE run button, pipe) it prints the digest and the exact `--confirm` command to run after review |
| `fv.py all --design D` | ordered run of every target after approval; reports updated |

## Targets without a clock of their own

A combinational module (or one without its own reset port) has no cycle of its own: its
inputs change when the registers around it change. Such a target omits `clock` and
`reset`, and `analyze` checks it inside a clocked ancestor P (`fv_context.py`):

| Step | What happens |
|---|---|
| Instance | the module's instance under the design top. Several instances: name one in `context.instance` (the error lists the paths). Instances in a generate loop or an instance array are refused |
| Context module P | the nearest ancestor that has registers, or `context.module` (any ancestor, for example the top, for more realistic inputs) |
| Clock | the clock of P that drives the registers in the fan-in of the module's inputs, the fan-out of its outputs and inside it (structural register graph of P, `fv_domains`). Several such clocks: name one in `clock` (a port of P). None: P's only clock |
| Reset | the reset of those registers (polarity and async/sync from the RTL), `cycles` from design.json; or `reset` (a port of P) |
| Several clocks in P | every clock of P is declared to the backends with its reset; the target's properties and spec models default to the corresponding clock unless they name `clock`/`domain` |
| Harness | `formal/targets/<id>/formal/context/fv_ctx_<id>.sv`: a renamed copy of P and of every module between P and the instance, exporting the module's ports as `fv_probe_*` outputs (an unconnected output is connected to its probe), and the top `fv_ctx_<id>` whose inputs are P's inputs and whose outputs are the module's ports. A P input named like a module port of another net is renamed `ctx_<name>`. The user's RTL is not modified |
| Expressions | the module's ports, P's input ports, the module's resolved integer parameters, spec models |
| Portable SVA | `fv_sva_checker.sv` ends with `bind P fv_sva_checker fv_bind (.clk(clk), .a(u_inst.a), ...)`: hierarchical references into the instance, for simulators and commercial formal tools |
| Cache | `context/context.json` holds the resolution; it is redone when the RTL, the settings, the frontend build or the target's `module`/`context`/`clock`/`reset` change |

P's inputs are free, so a property that depends on the design around P is checked only up
to that. Choose a higher `context.module` when the module's inputs must come from the real
pipeline (an access width only the decoder constrains); keep the nearest parent for speed.
`summary.md` (Targets), `formalizability.md` and `sva_catalog.md` show the context, the
instance, the clock and the reason it was chosen.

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
* `MODEL_SIGNAL`: `next` reads an unknown or internal (non-port) signal;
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
* `formal.timeout_s` is the per-property budget of each backend task (BMC and the
  proof phase each get it); it overrides the backend's `timeout_s` in `tools.json`,
  which is only the default.
* `formal.artifacts`: `"concise"` (default of the analysis flow; `init` writes it) or
  `"full"`. Concise keeps `formal/reports/` as the only human-facing folder
  (summary, formalizability, SVA catalog, handoff, CDC, JUnit, real waveforms),
  writes no rule copies or per-target report copies, and deletes the backend work
  directories and logs of properties that passed. Full keeps everything (debug,
  legacy flow).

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
| `reset_model` | `monotonic` (default) or `free` (experimental). `monotonic` matches `scope.reset_plan: initial_only`; with the default plan `free`, q3aformal does not explore a reset asserted again in mid-operation (noted in each result), while SymbiYosys/Yosys do |
| `reset_window` | search window after reset for covers and witnesses (default `max(32, 2 × depth)`). It is reduced automatically so that reset prefix + window + the property's own sequence span stay within the tool's 128-sample PDR offset limit; the reduction is noted in the result |
| `pdr_max_depth` | at most 128 |
| `max_queries` | query budget |
| `induction_k` | k for the induction engine |
| `memory_mib` | memory budget of one run, passed as `--memory-mib` (default: 60% of RAM divided by the runs that execute at the same time under `--jobs`, at most 8 GiB; a value set here applies to each run). The adapter also samples the run's resident memory every second and kills it at 1.25 × this value + 512 MiB (a `TIMEOUT` result naming the limit), because q3aformal does not keep to the budget in every phase |
| `cover_bounded_first_s` | default `30`: covers, activation covers and assumption witnesses first run a bounded witness search on at most this many seconds (and at most 15 % of the remaining budget), then PDR with the rest. A witness is usually shallow and the bounded check finds it in seconds where PDR can spend the whole budget. `0` runs PDR first |
| `bounded_fallback` | default `true`: an inconclusive PDR is followed by bounded checks of growing depth, which can give `BMC_PASS`. A depth that runs out of time does not end the series: event-mask check time is not monotonic in depth, and a clean deeper bound covers the shallower ones |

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

## answers.json (clarification answers)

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
| `next` | `trigger`, `expr`, optional `when` | trigger at *t* gives expr at *t+1*. If `expr` must hold in the trigger cycle itself (for example the cycle reset is released), use `always` with `when` |
| `response` | `trigger`, `response`, `min_delay`, `max_delay` (1..64) | response in `[t+min, t+max]` |
| `stability` | `trigger`, `signal`, `cycles` | `signal` keeps its trigger-cycle value for `cycles` edges after the trigger. For "held until accepted" use `cycles: 1` with the stall as trigger (`o_valid && !i_ready`): it re-arms on every stall cycle, so it covers a stall of any length and includes the accepting edge. `cycles: N` demands N edges even when the transfer is accepted sooner |
| `reset_value` | `expr` | async reset: `expr` holds while reset is active. Sync reset: `expr` holds on the edge **after** a sampled reset cycle (the flops take the value at that edge), even if reset was released meanwhile; a value required *during* a sync reset cycle is an `always` with `when: <reset active>` and `disable_reset: false` |
| `cover` | `expr`, optional `when` | reachability; `role: "cover"` only |

Roles are `assert`, `assume` and `cover`. Severity is `error` (the default for
assertions), `warning` or `info`. The native SVA action block follows it (`$error`,
`$warning`, `$info`); in formal a failure is a failure at any severity.

Role/kind combinations (`PROP_ROLE_KIND`):

* `role: "cover"` ⇔ `kind: "cover"`.
* `role: "assume"` only with `kind: "always"`. Its `expr` may read inputs, parameters
  and models built only from inputs (`ASSUME_OUTPUT` otherwise); its `when` may read
  DUT outputs (warning `ASSUME_OUTPUT_GUARD`). Write a "next-cycle" or "hold"
  environment rule as `always` with history in the guard, for example "the request
  stays high until it is accepted":
  `{"kind": "always", "role": "assume", "when": "prev(i_req) && !prev(o_ack)", "expr": "i_req"}`.
* `response`, `stability` and `reset_value` are assertions only.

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
signals     ports of the target and spec models only. Internal design state (a CSR,
            counter, FIFO or FSM register) is an error, EXPR_INTERNAL_SIGNAL: the checks
            see only the target's ports, so neither backend can observe it. Model the
            state from ports, pick a target whose ports expose it, or classify the spec
            point not_observable. A model's `next` reads ports, parameters and models
            only (MODEL_SIGNAL). Generated files are read with -noautowire, so a name
            no port provides is a Yosys error, never an undriven implicit net
constants   4'd15, 8'hFF, '0, '1, parameters (resolved at render time)
operators   ! ~ & | ^ && || == != === !== < <= > >= << >> + - * / % ?:
            (not `inside`, `dist` or `matches`: EXPR_OPERATOR. Yosys cannot parse them and
            the q3aformal P0 profiles reject them; write `(x == 2'd0) || (x == 2'd1)`.
            Not `and`, `or`, `not` either: in SVA they are property operators, not
            boolean ones; write `&&`, `||`, `!`)
functions   prev(x) rose(x) fell(x) stable(x) onehot(x) onehot0(x)
```

History functions take only a port (or model), or a constant slice or bit-select
of one (`prev(o_cnt[3:0])`, `rose(o_st[2])`), never an expression: write
`prev(a) && !prev(b)`, not `prev(a && !b)` (`EXPR_ARG`). They cannot
be nested and are not allowed in `reset_value`. History of the reset itself
(`!prev(i_rst_n) && i_rst_n`, `rose(i_rst_n)`) needs `disable_reset: false`: checks and
their history are sampled only outside reset, so otherwise the condition is constant or
never true (`PROP_RESET_HISTORY`). X/Z literals, `$past`, `|->`,
`|=>`, `##` and repetition are rejected.

Idioms: "changes" on a bus is `x != prev(x)` (`rose`/`fell` take one bit); "at most one
bit changes" (a Gray-coded pointer) is `onehot0(x ^ prev(x))`; "exactly one" is
`onehot(x)`.

### Shape checks

Legal properties that check less than they appear to:

| Code | Kind | Meaning |
|---|---|---|
| `COVER_IMPLICATION_SHAPE` | warning | A cover written as an implication (`!a \|\| b`, `a ? b : 1'b1`) is reached by any trace where `a` is false. Cover the scenario: `a && b`. |
| `COVER_INPUT_ONLY` | warning | A cover that reads only inputs (or models built from inputs) shows the assumptions allow the stimulus, not that the design reacts. Keep it when that is its purpose, and cover the reaction (an output or a spec model) separately. |
| `EDGE_AFTER_LEVEL_TRIGGER` | warning | A `next`/`response` consequent uses `rose`/`fell` while the trigger is a level. A trigger that holds two cycles starts a second attempt that needs a second edge, so the check fails while the signal just stays at its new value. Trigger on the event, or check the level. |
| `PROP_RESET_DISABLED` | error | The condition requires reset active, but the property is disabled while reset is active, so it is never evaluated. Use `reset_value`, or `disable_reset: false` for the release cycle. |
| `ASSUME_OUTPUT_GUARD` | warning | An assumption's guard reads a DUT output. The message also names guard outputs that no assertion checks: the environment rule then relies on design behaviour nothing verifies (assume-guarantee). |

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
`ACT-<REQ>-NN`. The cover asks for the trigger **early enough for the attempt to
finish inside the bound**: W cycles before it, with W = 1 for `next`, `max_delay` for
`response`, `cycles` for `stability`, and 0 for `always`, `reset_value` and
cross-domain responses. Assertions are weak at the bound: an attempt that starts in
the last W cycles is cut off and can never fail, so a bounded pass witnessed only by
such a trigger checked nothing. The cover is rendered `(trigger) ##W 1'b1`; its title
says "trigger at least W cycle(s) before the bound".

A cover that already states the same activation (same clock, reset handling, window
and an equivalent condition) is reused instead: an explicit cover (window 0, so only
for `always` assertions), or the `ACT-*` of an earlier assertion with the same
trigger, window and depth (its title lists every assertion it activates;
`--property ID` runs it with each of them). The assertion's `activation.status` is
one of:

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
| `PARTIAL` | some clauses are unformalized, activation is unchecked, a question is open, or no explicit cover of the feature's scenario was reached (activation witnesses only show the checks were triggered) | no (warning) |
| `BOUNDED` | everything passes, but some checks only to the bound | no (strict closure blocks) |
| `DEMONSTRATED` | every requirement formalized, every assertion proven and activated, and an explicit scenario cover reached (`scenario_covers`) | - |

Before any proof runs, the pipeline also fails with `FEATURE_NOT_CHECKED` when a
Mandatory feature has a clear temporal requirement but no assertion.

## Clock domains and CDC report

`formal/reports/cdc.{json,md}` (also `formal/schemas/domains.json`) lists clocks,
resets, port domains and crossings, from the RTL frontend's flattened register graph.

| Class | Severity | Meaning |
|---|---|---|
| `two_flop_sync` | info | A bit through synchronizer stages: flops whose only loads are same-domain flops, or a shift register kept as one vector (`reg_chain[1:0]` in a library 2-FF cell) |
| `handshake_data` | info | Data captured under an enable that contains a synchronized strobe (bundled data, possibly through decode logic). The source must hold it stable: check that with a cross-domain property |
| `memory_crossing` | info | A RAM written in one domain and read in another (FIFO storage). Safe only if the pointer protocol never reads a word being written: check it with properties |
| `related_clocks` | info | Source and destination clocks declared related (`clocks[].related_to`) |
| `multi_bit_sync` | warning | A bus through bit synchronizers. Bits can arrive in different cycles; needs gray code or a handshake |
| `possible_sync_chain` | warning | A multi-bit register the frontend abstracts as one node, fed by its own Q and one other-domain flop: probably a synchronizer cell, confirm it |
| `async_reset_crossing` | warning | An async reset driven by another domain's flop (RDC) |
| `logic_before_sync` | error | Combinational logic on source bits before the synchronizer (glitch hazard) |
| `unsynchronized` | error | A captured value used directly by logic (quasi-static configuration, or a bug) |

Configuration in `design.json`:

* `clocks[].related_to: "<clock name or signal>"` — the clocks share a source and a fixed
  phase (a tied or ratio clock): crossings between them are `related_clocks`.
* `formal.cdc.sync_cells: "<regex>"` — register names that mark library synchronizer
  cells whose internals the structural check cannot see. Off by default: a register
  merely *named* "sync" must never hide an unsafe crossing.

Only `error` crossings go to the RTL owner in `handoff.md`, one item each; warnings are
one review item per class for the verification engineer. Before the run,
`DOMAIN_NOT_CHECKED` (a domain with flops but no assertion) and `CDC_CROSSING_UNCHECKED`
(a crossing with no cross-domain property) are reported as contract gaps.

## Multi-clock / multi-reset designs

* `init` infers every clock and reset (async or sync, polarity, owning clock) and writes
  `clocks`/`resets` to `design.json`; `analyze` writes the CDC report.
* Every property on a multi-clock target names its `domain`. An end-to-end handshake
  across domains is a `response` with `response_domain`: the trigger is sampled in the
  source domain and the window counted in destination-clock edges. A divided synchronous
  clock is declared with `source` + `divide_by`; other clocks are asynchronous.
* Each domain's reset is held for its own `cycles`, then released or left free
  (`reset_plan`); spec-stated ordering is declared with `release_after`.
* Clocks are independent: SymbiYosys `multiclock on`, the Q3AFORMAL event-mask profile.
  Yosys `sat` refuses multi-clock designs. Bounds count global steps (any clock edge).
  Under `multiclock on` (also used when the RTL clocks flops on both edges of one clock)
  each assertion is sampled on its own property edge, as SVA samples it. It is not judged
  at the intermediate steps of other edges. Covers are still evaluated at every global
  step.
* Every domain that holds state needs an activated assertion (`DOMAIN_NOT_CHECKED` /
  `NOT_EXERCISED` block signoff). Metastability, MTBF and RDC ordering are out of scope.

## Bounds: required_depth (bounded results)

A `BMC_PASS` says nothing unless the bound covers the spec scenario. Declare it in the
analysis, in cycles of the property's clock, with the reason:

```json
{"id": "fifo", "module": "m_fifo", "depth": 24,
 "required_depth": 20, "required_depth_reason": "fill 8 entries, drain 8, 2 cycles latency, 2 reset"}
```

(`required_depth` may also be set per property.) `summary.md` judges every `BMC_PASS`:

| Shown | Meaning |
|---|---|
| `16 ≥ 12` | reached bound covers the declared scenario |
| `**10 < 12**` | bound short: the check never covered the scenario — blocks signoff (`bound_short`) |
| `**5 < 7**` | below the floor (reset prefix + the property's own window + 1): not one obligation completed |
| `16 (req. ?)` | no `required_depth` declared for the target (`required_depth_undeclared` item) |

On a multi-clock target the requirement is scaled by the number of clocks (bounds count
global steps; an approximation for clocks of comparable frequency). The reached bound is
the deepest *clean* bound the backend actually completed (`effective_depth`), not the
configured depth. Editing `required_depth` does not make results stale.

## Mutation testing (SVA strength)

`fv.py mutate --design D [--target ID] [--max-mutants 20] [--timeout 60]` makes small,
deterministic bug mutants of each target's RTL (the target module and its sub-hierarchy,
library cells excluded): negated `if` conditions (not reset conditions), `==`/`!=`,
`+`/`-`, `1'b0`/`1'b1`, a register stuck at its value, an output tied to 0, `&&`/`||`,
a comparison with or without equality (`<`/`<=`, `>`/`>=`; never an assignment or a
`for` header), and the constant a comparison tests off by one (`== 15` to `== 14`).
The last three are boundary and logic slips that checks of typical values miss. Each
mutant runs the target's passing assertions (bounded, short budget) and stops at the
first FAIL.

| Mutant status | Meaning |
|---|---|
| `KILLED` | an assertion failed on it (the SVA detects that bug) |
| `SURVIVED` | every assertion still passed: a behaviour no property checks, or an equivalent mutant |
| `INVALID` | the mutant does not elaborate; excluded from the rate |
| `UNKNOWN` | nothing was decided within the budget |

`formal/reports/mutation.{json,md}` has the kill rate per target and every survivor with
its file:line; `summary.md` shows the rate (marked stale when a target's SVA changed).
It needs current results (`analyze --run`) and is a quality measure, not evidence.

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
| `PROPERTY_CONSTANT` / `PROPERTY_DUPLICATE` | warning | A property field is constant, or two properties check the same thing (same clock, reset, timing and an equivalent condition). |
| `COVERAGE_NONE` / `COVERAGE_NO_COVER` | warning | Covers are missing. |
| `BOUNDED_ONLY` | info | No assertion is proven by induction. |

## Reports and project layout

```
formal/
  design.json, tools.json, .gitignore        inputs (commit)
  spec/spec_analysis.json, sva_approval.json authored (commit)
  spec/spec_points.md, rtl_modules.json      generated inventory read by the LLM
  regression/<target>.json                   baselines (commit)
  reports/                                   the only folder a human opens
    summary.md          start here: run mode, signoff readiness, features, targets,
                        needs attention (bounds, grouped errors), counterexamples, mutation
    formalizability.md  every spec point: verdict, reason, missing information, result
    sva_catalog.md      every SVA: native SystemVerilog, spec models, evidence, result
    handoff.md          open items for the spec, RTL and verification owners
    cdc.md              clock/reset domains and crossings
    mutation.md         SVA strength (after `fv.py mutate`)
    junit.xml           CI result, one suite per target
    waveforms/<ID>.vcd/.gtkw   real counterexamples and explicit cover witnesses only
  targets/ build/ state/ schemas/ src/       regenerated work area (gitignored)
```

Each `.md` has a `.json` twin. `formal.artifacts` is `"concise"` by default: no rule
copies, per-target engine projects keep only machine files (contract, generated SVA,
`results.json`), no synthetic waveforms, and backend work directories of passing
properties are deleted after the run (failing, vacuous, timed-out and unknown ones are
kept; BMC_PASS keeps its log). `"full"` keeps everything for debugging.
`formal/reports/backend_decision.json` exists only while the backend is unavailable.

## Human gates

| Gate | Who | How |
|---|---|---|
| Backend choice when the default is unavailable | user | answer the exit-3 options |
| RTL view when the frontend cannot read it | user | answer the exit-4 options |
| Clarification answers | human engineer or spec/RTL skill | fix the spec (preferred), or write `answers.json` |
| Generated SVA approval | human reviewer | read `sva_catalog.md`, then `fv.py approve-sva --design D --reviewer NAME` (type the digest prefix, or `--confirm <digest12>`) |
| Signoff exceptions, spec-SVA waivers | human | `formal/signoff_exceptions.json`, `formal/spec/spec_sva_waivers.json` |

The approval is bound to every target's contract and rendered SVA, so any change makes it
stale. To enforce the gates, install the PreToolUse hook (it blocks `approve-sva` and the
decision files for agents):

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
  "hooks": [{"type": "command",
             "command": "python3 <skill-dir>/hooks/guard_human_gates.py"}]}]}}
```

`FV_ALLOW_MISSING_SVA_APPROVAL=1` exists only for the skill's tests; results produced with
it are never signoff-ready.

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
| `doctor [--design F] [--backend NAME]` | Toolchain and backend availability |
| `init --top T --spec S --rtl R [--define M] [--source F] [--allow-blackboxes] [--frontend yosys] [--project DIR] [--out-dir DIR]` | Create `design.json`, `tools.json`, `.gitignore` and the analysis scaffold. Exit 4 (`RTL_NOT_READABLE`) when the RTL cannot be elaborated or has modules with no RTL |
| `analyze --design F` | Validate the analysis, build the targets, write the reports |
| `analyze --design F --run [--jobs N] [--target ID] [--property ID] [--backend B]` | Pre-review run (preview, never signoff). Targets run concurrently; one line per finished property; `--target` / `--property` re-run only those, the rest keep their last results (with `--property`, only results of the same backend build: after a tool upgrade the others are dropped with a warning, so re-run the whole target). Exit status reflects validation only |
| `analyze --design F --refresh-inventory` | Re-read spec and RTL into `spec_points.md` / `rtl_modules.json`; the analysis is kept |
| `analyze --design F --scaffold [--force]` | Rewrite the skeleton (`--force` discards the analysis) |
| `mutate --design F [--target ID] [--max-mutants N] [--timeout S]` | SVA strength by mutation (needs current results) |
| `approve-sva --design F --reviewer NAME [--confirm DIGEST12] [--print-digest]` | **Human only.** Record the SVA review |
| `all --design F [--jobs N] [--update-baseline] [--no-regress]` | Ordered run after approval, with regression per target |
| `handoff --design F` / `status` / `tools` | See `--help` |

Legacy-flow commands (`extract`, `prepare`, `validate`, `render`, `catalog`, `run`,
`review`, `report`, `regress`, `rules`): see [legacy.md](legacy.md).

Exit codes: `0` success; `1` verification, review, regression or signoff failure; `2`
usage or setup error; `3` backend unavailable; `4` RTL not readable (user decision
required for 3 and 4).

## Troubleshooting

| Symptom | Check |
|---|---|
| Exit 3 `BACKEND_UNAVAILABLE` | Ask the user: install Q3AFORMAL, or pick `--backend symbiyosys`, `yosys` or a configured commercial tool. |
| `UNSUPPORTED_CONSTRUCT` (q3aformal) | Read the tool's `file:line`; the installed profile cannot model the construct. Ask the user whether to switch backend. |
| `VACUOUS_PASS` / `ASSERTION_VACUOUS` | Over-constrained assumptions, a reset held too long, or a scenario the RTL never produces. Do not weaken the assertion. |
| `activation: UNCHECKED` | Raise `formal.depth` (or the property `depth`) until the `ACT-*` cover is reached. |
| `FEATURE_NOT_CHECKED` | Formalize the feature's clear temporal requirements, or report why they cannot be checked. |
| Blocking question | Hand `formal/reports/handoff.md` to the owner; do not answer it. |
| Exit 4 `RTL_NOT_READABLE` | Add the synthesis-view macro (`--define`) or the missing cell models (`--source`); otherwise ask the user (tool limitation). |
| `**N < M**` in the Depth column | The bound did not reach the spec scenario: raise `depth`/`timeout_s`, reduce the configuration, or add helper invariants. |
| Low mutation kill rate | Read the survivors in `mutation.md`: each is a behaviour no property checks (or an equivalent mutant). |
| `BMC_PASS` but not `PROVEN` | Add helper invariants (`induction_helpers`) or document the property in `scope.not_proven`. |
| Commercial result unrecognised | Test `result_pattern` against known PASS and FAIL logs. |
