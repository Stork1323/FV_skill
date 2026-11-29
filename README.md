# Formal SVA Skill (`formal-sva`)

`formal-sva` is a skill for turning a Hardware Description Specification into traceable SystemVerilog Assertions (SVA), running formal checks, reviewing quality, and keeping a regression baseline.

It is **spec-traceable**: requirements come from the specification, the skill can infer and generate SVA from features/requirements (and can also import SVA present in the spec), and results are reported with evidence.

## What it does

- Extracts reviewable requirements from a Hardware Description Specification (variable formats supported, e.g. Markdown/spec docs).
- Infers and generates SVA/properties from features and requirements; can also import/assertions found in the specification when present.
- Builds a formal contract (`formal_contract.json`) that maps requirements to properties.
- Supports internal design state in contracts/checks when needed (not limited to top-level ports), so main functions/features can be formalized.
- Requires human review/approval of generated SVA/properties before formal run/signoff.
- Renders standard SVA + backend harness files.
- Runs formal checks with **Q3AFORMAL** (default), with **SymbiYosys**, **Yosys** SAT, or a configured command backend as alternatives.
- Produces review, questions, SVA catalog, reports, and waveform evidence (VCD+GTKW+signals) for properties.
- Compares results against a committed regression baseline.

## Prerequisites

- Python 3 (skill scripts).
- For live formal runs:
  - `q3aformal-sourcecheck` for Q3AFORMAL backend (default).
  - `sby` (+ Yosys/solver) for SymbiYosys backend.
  - `yosys` for Yosys backend.
- Optional: `iverilog`/`vvp` for replay, `fst2vcd` for FST trace conversion.
- Commercial backends (e.g. VC Formal) require a licensed environment and backend configuration in `formal/tools.json`.

## Quick start

Run commands from the skill directory, or call scripts by path. `--design` points to the target project's `formal/design.json`.

Default formal backend is **Q3AFORMAL** (example/reference backend). You can also use SymbiYosys, Yosys, or a configured command backend.

```bash
# 1) Create formal/design.json scaffold
python3 scripts/fv.py init \
  --project /path/to/project \
  --top <top_module> \
  --spec /path/to/hardware-description-spec \
  --rtl src/rtl/filelist.f

# 2) Extract requirements from spec
python3 scripts/fv.py extract --design /path/to/project/formal/design.json

# 3) Build bundle for contract writing
python3 scripts/fv.py prepare --design /path/to/project/formal/design.json

# 4) Write/review formal/schemas/formal_contract.json (and human-readable contract.md), then validate
python3 scripts/fv.py validate --design /path/to/project/formal/design.json

# 5) Render and generate SVA catalog for human review (no results needed yet)
python3 scripts/fv.py render  --design /path/to/project/formal/design.json
python3 scripts/fv.py catalog --design /path/to/project/formal/design.json

# 6) COMPULSORY HUMAN GATE: review SVA/properties, then approve
python3 scripts/fv.py approve-sva \
  --design /path/to/project/formal/design.json \
  --reviewer "<human-name>" \
  --note "Reviewed generated SVA/properties"

# 7) Run formal, review, regress (default backend: q3aformal)
python3 scripts/fv.py run     --design /path/to/project/formal/design.json --backend q3aformal --jobs 4
python3 scripts/fv.py review  --design /path/to/project/formal/design.json
python3 scripts/fv.py regress --design /path/to/project/formal/design.json

# One-command ordered flow (after contract is ready and SVA approved)
python3 scripts/fv.py all --design /path/to/project/formal/design.json --backend q3aformal --jobs 4
```

## Workflow / Flow

The normal flow is:

1. **Init** (`init`)
   - Creates `formal/design.json` and standard formal directories.
   - Infers clock/reset when possible; confirm them.

2. **Extract** (`extract`)
   - Reads spec and produces reviewable extraction artifacts:
     - `formal/spec/requirements.md` (human-reviewable)
     - `formal/spec/requirements.json` (machine-readable)
     - `formal/spec/spec_sva.*` and `spec_sva_requirements.md` when spec contains SVA
   - Spec-authored SVA, when present, can be imported as `REQ-SVA-*` requirements and preserved by intent/role.

3. **Prepare** (`prepare`)
   - Builds design/interface bundle used for contract writing:
     - `formal/schemas/input_bundle.json`
     - `formal/schemas/design_interface.json`

4. **Contract** (human/LLM writes, then `validate`)
   - `formal/schemas/formal_contract.json` maps requirements to properties.
   - Every requirement needs a disposition: `formalized`, `partially_formalized`, `not_formalizable`, `assumption`, or `out_of_scope`.
   - Spec SVA requirements must map to properties with matching role and `spec_sva_id`.
   - Only explicit human-approved `formal/spec/spec_sva_waivers.json` can waive a compulsory spec SVA.

5. **Render** (`render`)
   - Generates SVA/harness files under `formal/src/generated/`.
   - Produces `fv_manifest.json` describing rendered properties, clocks/resets/domains.

6. **SVA/properties human approval** (`catalog`, `approve-sva`) — **compulsory gate**
   - Review generated SVA/properties in `formal/reports/sva_catalog.md` (results not required) and/or `formal/src/generated/*.sv`.
   - Record approval in `formal/spec/sva_approval.json` with `fv.py approve-sva --design ... --reviewer ...`.
   - Approval binds to contract+generated SVA digest; stale approvals are rejected before run/signoff.

7. **Run** (`run`)
   - Runs properties through selected backend.
   - Produces `formal/results/formal_results.json`, logs, report, JUnit.

8. **Review / Questions / Waveforms / Catalog** (`review`, `questions`, `waveforms`, `catalog`)
   - `review`: checks SVA quality/vacuity/constraint issues.
   - `questions`: reports blocking clarification items.
   - `waveforms`: writes `.vcd/.gtkw/.signals.json` per property; real traces are verification evidence, synthetic traces are illustrative/`NO_TRACE_AVAILABLE`.
   - `catalog`: writes `sva_catalog.md/json` describing every SVA, purpose, checks, status, and evidence.

9. **Regress** (`regress`)
   - Compares current results to `formal/regression/baseline.json`.
   - `--update` records a new baseline; strict gate prevents updating from bad/review-blocked states.

## Key concepts

### SVA generation and spec SVA import
The skill can infer and generate SVA/properties from features and requirements in the Hardware Description Specification. If the specification already contains SVA/assertions, extraction can import them as `REQ-SVA-*` requirements and preserve their intent/role by mapping them to properties with `spec_sva_id`. Do not silently drop, weaken, or convert imported assert/assume/cover semantics.

### Generated SVA/properties approval is compulsory
Before formal run/signoff, a human must review generated SVA/properties and record `formal/spec/sva_approval.json`. Review the human-readable `formal/reports/formal_contract.md` and `formal/reports/sva_catalog.md` (catalog can be generated without results). Generated checker source is optional for review. Approval binds to the contract+generated SVA digest; stale approvals are rejected.

### Signoff semantics
- `signoff_ready`: execution/bounded verification gates passed (no unresolved mandatory obligations, no blocking review/regression, no failing assumptions).
- `strict_signoff_ready` / `formal_closure_ready`: stricter closure gate. Requires full proof closure for formalized requirements, or explicit scoped approved exceptions in `formal/signoff_exceptions.json`. Bounded `BMC_PASS` alone is not formal closure.

### Multi-clock/reset domains
Contracts can declare:

- `design.clock/reset` as defaults.
- `design.clocks[]` / `design.resets[]` for named domains.
- Per-property `clock`, `reset`, or `domain`.

Render/run bind each property to its declared domain. CDC/metastability/MTBF/analog timing are out of scope unless explicitly modeled.

### Waveform evidence
For each property, the skill emits:

- `formal/reports/waveforms/<PROP>.vcd`
- `formal/reports/waveforms/<PROP>.signals.json`
- `formal/reports/waveforms/<PROP>.gtkw` (GTKWave save, best-effort preselected signals)
- `formal/reports/waveforms/<PROP>.signals.json` (signals of interest + CEX summary)
- `formal/reports/waveforms/index.json`

Real backend traces are used when available. If no real trace is available, the skill still emits a labeled synthetic VCD/GTKW/signals for debug convenience, but marks it `illustrative` / `NO_TRACE_AVAILABLE` (not verification trace evidence).

## Project artifacts (target project)

A typical target project gets:

```text
<project>/
  <hds>/                            # Hardware Description Specification (format may vary)
    <spec files>
  formal/
    design.json                     # manifest: paths, top, clock/reset, backend, depth
    tools.json                      # backend/tool config (default: q3aformal)
    rules/                          # generated project rules
    spec/
      requirements.md               # human-reviewable extraction
      requirements.json             # machine-readable extraction
      spec_sva.json/.md             # SVA found in spec (if any)
      spec_sva_import.json          # contract import candidates
      spec_sva_requirements.md      # imported REQ-SVA requirements (if any)
      spec_sva_waivers.json         # human-approved SVA waivers (only when needed)
      extraction_approval.json      # legacy extraction approval (optional)
      sva_approval.json             # compulsory generated SVA/properties approval
    schemas/
      input_bundle.json             # prepare output
      design_interface.json         # prepare output
      formal_contract.json          # requirement->property contract (source of truth)
    src/generated/                  # rendered SVA/harness/manifest (optional for human review)
    build/                          # backend build artifacts
    results/
      formal_results.json
    reports/
      report.md / report.json
      junit.xml
      formal_contract.md            # human-readable contract review
      sva_catalog.md / .json
      sva_review.md / .json
      questions.md / .json
      waveforms/                    # PRP-XXX.vcd + PRP-XXX.gtkw + PRP-XXX.signals.json
    regression/
      baseline.json
    state/
      pipeline.json
```

## Skill file structure

```text
skills/formal-sva/
  README.md                         # This file
  SKILL.md                          # Skill behavior/instructions for agents
  scripts/
    fv.py                           # CLI entry point
    fv_pipeline.py                  # Ordered pipeline + extraction approval gate
    fv_extract.py                   # Spec extraction + spec SVA merge
    fv_contract.py                  # Contract validation
    fv_render.py                    # SVA/harness rendering
    fv_run.py                       # Backend execution + result aggregation
    fv_q3aformal.py                 # Q3AFORMAL backend adapter
    fv_sby.py / fv_yosys.py         # Backend adapters
    fv_waveform.py                  # VCD+GTKW evidence generation
    fv_review.py / fv_regress.py    # Review and regression
    fv_*.py                         # Supporting utilities
  prompts/
    extract.md                      # Extraction prompt guidance
    contract.md                     # Contract-writing prompt guidance
  rules/                            # Rule templates copied into target projects
  schemas/
    formal_contract.schema.json     # Contract schema
  templates/                        # Contract/pattern templates
  examples/
    counter/                        # Small single-clock example
    dual_clock/                     # Multi-clock domain fixture
  tests/                            # Unit/integration/live qualification tests
  docs/                             # Validation/report/integration notes
```

## Useful commands

```bash
# Check toolchain/backends
python3 scripts/fv.py doctor

# Validate contract only
python3 scripts/fv.py validate --design /path/to/project/formal/design.json

# Run with a specific backend
python3 scripts/fv.py run --design ... --backend q3aformal --jobs 1
python3 scripts/fv.py run --design ... --backend symbiyosys --jobs 2
python3 scripts/fv.py run --design ... --backend yosys --jobs 1

# Generate waveform evidence from existing results
python3 scripts/fv.py waveforms --design /path/to/project/formal/design.json

# Generate human-readable SVA catalog (review before approval)
python3 scripts/fv.py catalog --design /path/to/project/formal/design.json

# Approve generated SVA/properties after human review
python3 scripts/fv.py approve-sva --design /path/to/project/formal/design.json --reviewer "<human-name>"

# See pipeline state
python3 scripts/fv.py status --design /path/to/project/formal/design.json
```

## Caveats / limits

- **Bounded vs proven**: `BMC_PASS` is bounded; only `PROVEN` is an inductive proof. `NOT_REACHED_WITHIN_BOUND` is not unreachability proof.
- **CDC/cross-domain**: domain binding is supported, but metastability/MTBF/analog CDC effects are out of scope unless explicitly modeled.
- **Commercial backends**: command adapters can be configured, but live qualification requires a licensed environment. Report live qualification separately from mocked/conformance tests.
- **Spec SVA waivers**: use only with human approval; waivers are explicit exceptions, not normal flow.
