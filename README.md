# Formal SVA Skill (`formal-sva`)

`formal-sva` turns a Hardware Description Specification into traceable
SystemVerilog Assertions (SVA) that check the design's main functions, runs
formal verification, and reports what the specification does not settle.

It analyzes every point of the specification (features, requirements, the
spec's own assertions and coverage points) and produces **two reports for human
review**:

1. **Formalizability report** (`formal/reports/formalizability.md`): which spec
   points can become SVA, which only partly, and which cannot. Each point gets
   its reason, the missing information, who must supply it (spec, RTL or
   engineer) and a recommendation.
2. **SVA catalog** (`formal/reports/sva_catalog.md`): every SVA, grouped by
   verification target, with its native SystemVerilog, the spec point, the
   verbatim evidence, the spec models it uses and its result.

`formal/reports/summary.md` is the entry point: run mode, signoff readiness,
features, targets, what needs attention (with counterexample tables and bound
checks) and the SVA strength measured by mutation. A human reviews the reports
and approves the SVA before the formal run counts.

## What it does

- Analyzes the specification point by point. The analysis
  (`formal/spec/spec_analysis.json`) is the only LLM-authored file; everything
  else is deterministic, standard-library Python.
- Checks the main functions (counters, FIFOs, FSMs, handshakes, data paths), not
  just reset values. Properties sit on **verification targets**: the top level
  or the sub-module whose ports expose the behaviour, so CSR configuration
  fields become free inputs.
- Checks modules without a clock of their own (decoders, hazard/forwarding
  units, load/store aligners) inside their clocked parent, on the parent clock
  that drives the registers around them. Nothing is added to the RTL.
- Uses **spec models** (auxiliary registers) for state the ports do not show,
  such as the committed PERIOD, a reference FIFO or cycles since the last tick.
- Writes each check once: properties that mean the same thing, however they are
  written, are rejected (`PROPERTY_DUPLICATE`), and spec points that state the
  same behaviour share one property through `covered_by`.
- Follows established assertion and coverage practice: covers show the
  scenario happening (not only that a check started), and the validator flags
  properties that check less than they appear to.
- Accounts for every ID-defined spec point. Verbatim evidence for those points is
  taken from the spec inventory, so the LLM writes verdicts and SVA, not quotes.
- Never guesses. Ambiguous, incomplete or conflicting behaviour is reported to
  its owner (spec author or spec skill, RTL designer or RTL skill, verification
  engineer) in `formal/reports/handoff.md`. It also stops (exit 4) instead of
  guessing clocks or resets when the RTL cannot be read or has missing cells.
- Uses **Q3AFORMAL** by default for reading the RTL and proving; **SymbiYosys**,
  **Yosys** SAT or a commercial command backend on request.
- Judges every bounded result against the depth the spec scenario needs
  (`required_depth`), and blocks signoff when the bound is too short.
- Measures SVA strength by **mutation**: small bug mutants of each target's RTL,
  kill rate and the survivors to review (`fv.py mutate`).
- Supports any number of clock and reset domains, with a structural CDC report
  that recognises synchronizer cells, handshake (bundled) data and RAM crossings.
- Blocks signoff on vacuous passes, unactivated assertions, short bounds and
  features that are not demonstrated.
- Writes real counterexample/cover waveforms (VCD + GTKW) only, and keeps a
  regression baseline per target.

## Prerequisites

- Python 3.9+ (standard library only).
- Q3AFORMAL (`q3aformal-sourcecheck` or `q3aformal`): the default RTL frontend
  and the default backend. If it is not on `PATH`, set `Q3AFORMAL_HOME` or
  `backends.q3aformal.search_paths` in `formal/tools.json`.
- Optional: Yosys, to read the RTL instead (`formal.frontend: "yosys"` in
  `design.json`, or `init --frontend yosys`).
- A formal backend:
  - Q3AFORMAL, the default;
  - SymbiYosys (`sby`, with Yosys and a solver);
  - Yosys (`sat`, single clock only);
  - a commercial tool through a `command` backend in `formal/tools.json`
    (needs a licensed environment).
- Optional: `iverilog`/`vvp` for counterexample replay, `fst2vcd` for FST traces.

If Q3AFORMAL or the selected backend is unavailable, the CLI exits with code
**3** (`BACKEND_UNAVAILABLE`) and writes the options to
`formal/reports/backend_decision.json`: install Q3AFORMAL, switch to SymbiYosys
or Yosys (and read the RTL with Yosys), or configure a commercial tool. The
skill asks the user; it never installs or switches on its own.

## Quick start

```bash
# 1) Check the toolchain (exit 3 = backend unavailable: choose an option)
python3 scripts/fv.py doctor

# 2) Scaffold: design.json, clocks/resets, the spec-point inventory and the RTL module list.
#    Without --project the project (and every generated output) is the current directory;
#    --out-dir sends generated outputs elsewhere.
#    Exit 4 (RTL_NOT_READABLE): the RTL frontend could not elaborate the design. The message
#    gives file:line and the `ifdef macros the RTL tests; usually add --define <SYNTH_MACRO>.
python3 scripts/fv.py init --top <top_module> \
  --spec /path/to/spec.md --rtl /path/to/rtl/filelist.f [--define MACRO] [--source cell.sv] \
  [--project DIR] [--out-dir DIR]

# 3) LLM step: fill formal/spec/spec_analysis.json following prompts/analyze.md

# 4) Validate, build one formal target per module, write the two reports
python3 scripts/fv.py analyze --design formal/design.json

# 5) Pre-review formal run (never signoff): targets run in parallel, one line per property.
#    Re-check one fixed property with --property ID, one target with --target ID.
python3 scripts/fv.py analyze --design formal/design.json --run --jobs 4 [--backend symbiyosys]

# 5b) SVA strength: bug mutants of each target's RTL; survivors = behaviour no property checks
python3 scripts/fv.py mutate --design formal/design.json

# 6) Human gate (the reviewer, never the agent): review both reports, then approve
python3 scripts/fv.py approve-sva --design formal/design.json --reviewer "<name>"

# 7) Ordered formal run of every target (default backend: q3aformal)
python3 scripts/fv.py all --design formal/design.json --jobs 4
```

Or simply ask the agent:

> Use `formal-sva` to generate SVA and verify `TOP_DESIGN` with the spec in `/path/to/spec/`.

## Workflow

| # | Step | Command / artifact | Who |
|---|---|---|---|
| 1 | Check the toolchain | `fv.py doctor [--backend B]` | agent; the user decides on exit 3 |
| 2 | Scaffold | `fv.py init ... [--define M] [--source F]` | agent; the user decides on exit 4; confirm clocks/resets |
| 3 | Analyze the spec | `formal/spec/spec_analysis.json` per [prompts/analyze.md](prompts/analyze.md) | LLM |
| 4 | Build and validate | `fv.py analyze --design D` | agent; fix every error |
| 5 | Pre-review run | `fv.py analyze --design D --run --jobs N` | agent; triage `summary.md` |
| 6 | Re-check | `fv.py analyze --design D --run --property ID` (or `--target ID`) | agent, after fixing a property |
| 7 | SVA strength | `fv.py mutate --design D` | agent; review survivors |
| 8 | Review and approve | the reports, then `fv.py approve-sva` | **human** |
| 9 | Ordered run | `fv.py all --design D [--update-baseline]` | agent |
| 10 | Report | relay `formal/reports/summary.md` | agent |

`D` is `<project>/formal/design.json`.

### 2. Scaffold (`init`)

- Writes `formal/design.json` and `formal/tools.json` (default backend and RTL
  frontend: `q3aformal`).
- Elaborates the RTL with Q3AFORMAL and infers every clock and reset, including
  resets driven through reset synchronizers. Writes `formal/schemas/domains.json`
  and `formal/reports/cdc.md`.
- Writes the spec-point inventory `formal/spec/spec_points.md` (ID-defined
  points, normative sentences, invariants), the RTL module list
  `formal/spec/rtl_modules.json` (target candidates and their ports) and a
  scaffold `formal/spec/spec_analysis.json`.
- Outputs go to the project directory (default: the current directory), or to
  `--out-dir` when given (recorded as `output_dir` in `design.json`).

### 3. Analyze the spec (LLM)

For each spec point the analysis records:

- `verdict`: `formalizable`, `partially_formalizable` or `not_formalizable`;
- `reason_class` and `reason`: for example `ambiguous`, `missing_information`,
  `needs_model`, `structural`, `liveness_unbounded`, `cdc_metastability`;
- `missing[]`: the information needed, who supplies it (`spec`, `rtl`,
  `engineer`) and a recommendation;
- `properties[]`: the SVA, on a named target;
- `covered_by[]`: properties of other items that already check this point;
- `findings[]`: what a failing property revealed, and its owner;
- per target, `required_depth` + `required_depth_reason`: how deep the spec
  scenario is (fill and drain a FIFO, one counter period...), used to judge
  bounded results.

For ID-defined points `source`/`quote` are pre-filled from the inventory (or
derived when omitted), and one item may group several IDs that share a verdict.

"Not visible at the top-level ports" is not a valid reason. The analysis must
pick the sub-module where the behaviour is visible, or add a spec model.

### 4. Build and validate (`analyze`)

- Checks the inventory (every ID-defined point is accounted for), the evidence
  quotes against the cited spec lines, verdict/reason consistency and property
  targets.
- Refuses a target that instantiates modules with no RTL (black boxes).
- Rejects duplicate properties on a target (same role, clock, reset handling,
  timing and logically equivalent conditions) and warns when one is implied by
  another (`PROPERTY_IMPLIED`).
- Builds one engine project per target under `formal/targets/<id>/formal/`
  (requirements, contract, rendered SVA) and validates each contract. Besides
  syntax and signals, the validator flags shapes that check less than they
  appear to: a cover written as an implication (`!a || b`), a cover over inputs
  only, `rose`/`fell` after a level trigger, a condition that needs reset active
  in a reset-disabled property, and `and`/`or`/`not` used as boolean operators.
- Writes `summary`, `formalizability`, `sva_catalog` and `handoff` (`.md` + `.json`)
  in `formal/reports/`.

### 5. Pre-review run (`analyze --run`)

Runs every target (concurrently, sharing `--jobs`) and prints one line per
finished property. The results are a preview, never signoff-ready. Triage from
`formal/reports/summary.md`:

- **FAIL**: the *Counterexamples* section shows the signals of interest cycle by
  cycle; the waveform (`formal/reports/waveforms/<ID>.vcd` + `.gtkw`) and the log
  are linked. If the property misstates the spec, fix it and re-run only that
  property (`--property ID`); if the RTL or the spec is at fault, keep it and
  record a finding for its owner.
- **BMC_PASS**: the Depth column compares the reached bound with
  `required_depth` (`16 ≥ 12`, **`10 < 12`** = bound short, blocks signoff).
- **ERROR**: grouped by the tool's message (often an unsupported construct).
- **STALE**: the SVA changed since the target ran.

Never weaken a property to make it pass.

### 5b. SVA strength (`mutate`)

`fv.py mutate --design D [--target ID] [--max-mutants 20] [--timeout 60]` plants
small bugs in each target's RTL (negated conditions, `==`/`!=`, `+`/`-`,
constants, stuck registers and outputs, `&&`/`||`, `<`/`<=` boundaries, a
compared constant off by one) and runs the passing assertions on each mutant. `formal/reports/mutation.md` gives the kill rate and every survivor with
its file:line: a behaviour no property checks, or an equivalent mutant. It is a
quality measure of the SVA, not verification evidence.

### 6. Human approval (`approve-sva`)

The reviewer reads both reports and runs `approve-sva`. The approval is bound to
a digest of every target's contract and rendered SVA, so any change makes it
stale.

- From a terminal, the command shows the targets and the digest and asks for
  its first 12 characters (it prompts through `/dev/tty` when stdin is not a
  terminal).
- Non-interactively, pass `--confirm <first 12 chars of the digest>`.
- With no terminal and no `--confirm`, it approves nothing; it prints the
  digest and the exact command to re-run after review.
- `--print-digest` prints the current digest and exits.

### 7. Ordered run (`all`)

Rebuilds every target, refuses a stale or missing approval, runs each target
with review, and refreshes the reports with the final results
(`formal/reports/summary.md` first). The per-target machine record is
`formal/targets/<id>/formal/results/formal_results.json`.

## Key concepts

### Verification targets and spec models

A target is a module (top or sub-module) with its own parameters, clock, reset,
depth and models. Main functions usually live in sub-modules configured by CSR
fields; on a sub-module target those fields are free inputs, so the proof covers
every configuration. Use the top level for reset values and integration.

A module without its own clock or reset is still a target: omit `clock` and
`reset`, and `analyze` checks it inside its nearest clocked parent (or the
ancestor named in `context`), sampled on the parent clock that drives the
registers feeding or reading it. The generated copy of the parent exports the
module's ports; the user's RTL is not changed.

A spec model is an auxiliary register defined by `next`, `reset_value` and
`width`. It encodes the **spec's** rule, never a copy of the RTL. Assertions
then compare the DUT ports with the model, for example `o_data == m_q0` when
valid.

### Feature coverage and vacuity

- Every conditional assertion gets an automatic activation cover (`ACT-*`).
  It asks for the trigger early enough for the check to finish inside the
  bound (1 cycle before it for `next`, `max_delay` for `response`, `cycles` for
  `stability`): an attempt the bound cuts off can never fail, so it is no
  evidence. A pass whose trigger is never reached in time is `VACUOUS_PASS` and
  blocks. Assertions with the same trigger and window share one `ACT-*`.
- A Mandatory feature is `DEMONSTRATED` only when its clear requirements are
  asserted, its assertions are activated and an explicit cover of its main
  scenario is reached. Activation covers alone leave it `PARTIAL` (a warning).
  A feature that is `FAILING`, `NOT_CHECKED`, `NOT_EXERCISED` or blocked by a
  question blocks signoff unless a human-approved exception exists.
- Contract gaps are reported: `FEATURE_NOT_CHECKED`, `FEATURE_NO_COVER`,
  `CLEAR_REQUIREMENT_EXCLUDED`, `DOMAIN_NOT_CHECKED`, `CDC_CROSSING_UNCHECKED`.

### Ambiguity handoff

`fv.py handoff` writes `formal/reports/handoff.{md,json}`: every open question,
missing piece of information, finding, unchecked domain and unsafe crossing,
routed to the spec, RTL or verification owner. The JSON is meant for an
orchestrating agent that dispatches items to a spec or RTL generation skill.

### RTL frontend

Q3AFORMAL reads the RTL by default. Its elaboration gives the ports, parameters,
hierarchy and black boxes; its preprocessed tokens feed a structural dataflow
pass for the clock/reset/CDC analysis; and its event schedule cross-checks each
register's clock and async reset (`AGREES` / `DISAGREES` in `cdc.md`, or
`SKIPPED` with the reason when Q3AFORMAL cannot lower the whole design). Modules
without RTL are stubbed and reported as black boxes. Set
`"formal": {"frontend": "yosys"}` to read the RTL with Yosys instead. Details
are in [docs/reference.md](docs/reference.md#rtl-frontend).

### Multi-clock / multi-reset designs

- Clocks, resets and crossings are found structurally. Crossing classes:
  `two_flop_sync` / `multi_bit_sync` (synchronizer stages, including library
  cells that keep the chain in one vector), `handshake_data` (data captured
  under a synchronized strobe), `memory_crossing` (RAM written and read in
  different domains), `related_clocks`, `possible_sync_chain` (to confirm),
  `async_reset_crossing`, `logic_before_sync` and `unsynchronized`. Only the last
  two go to the RTL owner.
- Declare tied or ratio clocks with `clocks[].related_to`; optionally name library
  synchronizer cells with `formal.cdc.sync_cells`.
- Every property names its domain when there is more than one clock. A
  cross-domain handshake is a `response` with `response_domain`. A divided
  synchronous clock uses `source` + `divide_by`; other clocks are asynchronous.
- Each reset is held for its own cycles; spec-stated reset ordering uses
  `release_after`.
- Clocks are independent: SymbiYosys `multiclock on`, the Q3AFORMAL event-mask
  profile. Yosys `sat` refuses multi-clock designs.
- Metastability/MTBF and reset-ordering (RDC) proofs are out of scope; they are
  reported, not claimed.

### Signoff semantics

- `signoff_ready`: no failing or vacuous property, every Mandatory feature
  demonstrated, every domain checked, no blocking review or regression issue,
  and a current human approval.
- `strict_signoff_ready` / `formal_closure_ready`: also requires full proofs
  (`PROVEN`) for formalized requirements, or approved exceptions in
  `formal/signoff_exceptions.json`. `BMC_PASS` alone is not closure.

### Human gates

| Gate | Who | How |
|---|---|---|
| Backend choice when the default is unavailable | user | answer the exit-3 options |
| Clarification answers | engineer or spec/RTL skill | fix the spec (preferred), or `formal/spec/answers.json` with `answered_by` and `question_sha256` |
| SVA approval | human reviewer | `fv.py approve-sva` |
| Signoff exceptions, spec-SVA waivers | human | `formal/signoff_exceptions.json`, `formal/spec/spec_sva_waivers.json` |

The agent never runs `approve-sva` (except `--print-digest`) and never writes
these decision files. To enforce this, install the PreToolUse hook:

```json
{"hooks": {"PreToolUse": [{"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
  "hooks": [{"type": "command",
             "command": "python3 <skill-dir>/hooks/guard_human_gates.py"}]}]}}
```

### Waveform evidence

Waveforms are written to `formal/reports/waveforms/` only for real solver traces:
counterexamples and explicit cover witnesses (`<ID>.vcd` + `<ID>.gtkw` with the
signals of interest preselected). No synthetic waveforms are produced. The same
signals, sampled per clock cycle, appear in `summary.md` for every FAIL.

## Project artifacts (target project)

```text
<project>/
  <spec>, <rtl>                         inputs (read-only, hashed for provenance)
  formal/
    design.json, tools.json             configuration (commit)
    .gitignore                          written by init: ignores the work area below
    spec/
      spec_analysis.json                LLM analysis: verdicts, reasons, missing info, targets, SVA (commit)
      spec_points.md                    generated spec-point inventory
      rtl_modules.json                  generated target candidates and ports
      sva_approval.json                 human approval of the SVA (commit)
    regression/<target>.json            regression baseline per verification target (commit)
    reports/                            the only files a human needs
      summary.md / .json                start here: verdict, features, targets, what needs attention
      formalizability.md / .json        report 1: what can / cannot become SVA, and why
      sva_catalog.md / .json            report 2: every SVA with its spec trace and result
      handoff.md / .json                open items for the spec, RTL and verification owners
      cdc.md / .json                    clock/reset domains and crossings
      mutation.md / .json               SVA strength: mutants killed, survivors (after `fv.py mutate`)
      junit.xml                         CI result, one suite per target
      waveforms/<ID>.vcd / .gtkw        real counterexamples and cover witnesses only
      backend_decision.json             written only when the backend is unavailable
    targets/<id>/formal/                work area: engine project per target (regenerated)
      design.json, schemas/formal_contract.json, src/generated/, results/formal_results.json
    build/ state/ schemas/              work area (regenerated)
```

`formal.artifacts` in `design.json` selects the output policy. `"concise"` (the
default of this flow) writes the reports above and keeps the work area minimal:
no rule copies, no per-target report copies, no synthetic waveforms, and the
backend work directories and logs of passing properties are deleted after each
run (failing, vacuous, timed-out and unknown ones are kept for triage).
`"full"` keeps every intermediate file for debugging; the legacy flow uses it.

With `--out-dir`, generated files (reports, targets, inventory, schemas, build,
state) go under that directory instead of the project. The authored files,
`design.json`, `tools.json`, `spec_analysis.json` and `sva_approval.json`, stay
in the project's `formal/`.

## Skill file structure

```text
skills/formal-sva/
  README.md                             this file
  SKILL.md                              agent instructions
  scripts/
    fv.py                               CLI entry point
    fv_analysis.py                      spec analysis: inventory, validation, targets, the two reports
    fv_q3a_frontend.py                  Q3AFORMAL RTL frontend: elaboration, black-box stubs, dataflow graph
    fv_bundle.py / fv_domains.py        init/prepare, clock/reset/CDC structural analysis
    fv_coverage.py                      activation, feature and domain coverage, contract gaps
    fv_handoff.py                       ambiguity/gap routing to spec, RTL and verification owners
    fv_pipeline.py                      ordered pipeline and approval gates
    fv_contract.py / fv_render.py       contract validation, SVA/harness rendering
    fv_context.py                       clockless modules checked inside their clocked parent
    fv_equiv.py                         meaning-level property comparison (duplicates, shared covers)
    fv_run.py                           backend execution and result aggregation
    fv_q3aformal.py                     Q3AFORMAL adapter (default)
    fv_sby.py / fv_yosys.py             SymbiYosys and Yosys adapters
    fv_tools.py                         backend selection and the exit-3 decision
    fv_waveform.py                      VCD + GTKW evidence
    fv_review.py / fv_regress.py        review and regression
    fv_mutate.py                        mutation testing (SVA strength)
    fv_extract.py                       legacy requirement extraction
    fv_*.py                             supporting utilities
  prompts/
    analyze.md                          spec-analysis prompt (default flow)
    contract.md, extract.md             legacy flow prompts
  hooks/guard_human_gates.py            PreToolUse hook for the human gates
  rules/                                policy rules (read from the skill; copied into projects only in full mode)
  schemas/formal_contract.schema.json   contract schema
  templates/                            contract and pattern templates
  examples/
    counter/                            single-clock example
    dual_clock/                         multi-clock fixture
    cdc_handshake/                      two-domain handshake with reset ordering
  tests/                                unit, integration and live-backend tests
  docs/                                 reference, legacy flow, validation, reports, Q3TUI integration
  reviews/                              validation report, Q3AFORMAL issue report and repros
```

## Useful commands

```bash
# Toolchain / a specific backend
python3 scripts/fv.py doctor [--backend symbiyosys]

# Validate and report only, without building targets
python3 scripts/fv.py analyze --design formal/design.json --no-build

# Pre-review run with a specific backend; re-run one target or one property
python3 scripts/fv.py analyze --design formal/design.json --run --backend q3aformal --jobs 4
python3 scripts/fv.py analyze --design formal/design.json --run --target fifo
python3 scripts/fv.py analyze --design formal/design.json --run --property PRP-FIFO-003-01

# Re-read the spec/RTL after adding defines or cell models (keeps the analysis)
python3 scripts/fv.py analyze --design formal/design.json --refresh-inventory

# SVA strength by mutation
python3 scripts/fv.py mutate --design formal/design.json --target fifo --max-mutants 20

# Ambiguity/gap handoff for the spec and RTL owners
python3 scripts/fv.py handoff --design formal/design.json

# Current approval digest (safe for agents)
python3 scripts/fv.py approve-sva --design formal/design.json --print-digest

# Non-interactive approval (human reviewer only)
python3 scripts/fv.py approve-sva --design formal/design.json --reviewer "<name>" --confirm <digest12>

# Ordered run with a specific backend
python3 scripts/fv.py all --design formal/design.json --backend symbiyosys --jobs 4

# Pipeline state
python3 scripts/fv.py status --design formal/design.json
```

Full command, file-format and status tables are in
[docs/reference.md](docs/reference.md).

## Legacy flow

The earlier flow (extract `requirements.md`, hand-write a contract, then
`validate`/`render`/`run`) is still available with `init --legacy-extraction`,
but it is not the default. See [docs/legacy.md](docs/legacy.md).

## Caveats / limits

- **Bounded vs proven**: `BMC_PASS` is bounded; only `PROVEN` is a proof.
  `NOT_REACHED_WITHIN_BOUND` does not prove a cover unreachable. A bounded result
  is only as good as `required_depth`, which the analysis derives from the spec.
- **Mutation** measures the SVA, not the design; survivors can be equivalent
  mutants.
- **Pre-review results** are a preview. A point counts as verified only after
  approval and the ordered run.
- **Q3AFORMAL**: it cannot constrain the first cycle, so reset-dependent checks
  are often bounded; some SystemVerilog constructs are rejected
  (`UNSUPPORTED_CONSTRUCT`), in which case the skill asks before switching
  backend. Details are in [docs/validation.md](docs/validation.md).
- **Configuration**: only the parameters chosen per target are checked;
  top-level parameters must be integers.
- **CDC**: crossings are classified structurally; metastability, MTBF and RDC
  ordering are not proven. The Q3AFORMAL frontend abstracts multi-bit registers,
  so some synchronizers are reported as `possible_sync_chain` to confirm.
- **Run time**: each property gets the full `formal.timeout_s` budget when the
  solver does not finish; large targets can take hours on Q3AFORMAL.
- **Validation status** on 21 real IPs: [reviews/formal-sva-validation-2026-11-29.md](reviews/formal-sva-validation-2026-11-29.md).
- **Unbounded liveness** ("eventually") cannot be formalized in the portable
  subset; a bounded `response` is used only when the spec gives the deadline.
- **Commercial backends**: live qualification needs a licensed environment and is
  reported separately from mocked tests.
