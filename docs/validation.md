# Validation record

This record separates **current reproducible validation** from **historical evidence**.

## Current validation (this workspace)

- **Date:** 2026-11-29
- **Python:** 3.9.6
- **Q3AFORMAL:** `q3aformal-sourcecheck` build `1e49b9fc…` (AppleClang 21, arm64, development features enabled), from `~/.local/bin/q3aformal`. **Default backend.**
- **Yosys:** 0.71+post; **SBY:** v0.71
- **Commercial formal tools:** not installed; the VC Formal adapter is mock/conformance-tested only.

### Portable unit suite

```bash
python3 -m unittest discover -s tests -v
```

**Result: 210 tests, OK.**

| File | What it covers |
|---|---|
| `test_formal_sva.py` | contract validation, extraction/evidence, rules, render, regression, signoff, pipeline |
| `test_soundness.py` | history gating, reset model, depth rules, multi-clock, stale traces, synthetic VCD, regression semantics, ACT covers; live bug mutants on yosys/sby |
| `test_q3aformal_adapter.py` | mocked status, flag and JSON-strictness cases; live runs that skip without the tool |
| `test_correctness_gates.py` | backend unavailable (exit 3), no `tools.json` rewrite, activation/VACUOUS_PASS, feature verdicts, contract gaps, answer binding, handoff routing, approval gate, hook |
| `test_live_backends.py` | live yosys/sby qualification |
| `test_analysis.py` | spec inventory, analysis validation, per-target build, reports, findings, approval, ordered run, black-box refusal |
| `test_models.py` | spec-model registers: validation, render, live mutants |
| `test_domains.py` | structural clock/reset/CDC analysis on both RTL frontends, init inference, domain coverage, live cdc_handshake |
| `test_q3a_frontend.py` | Q3AFORMAL RTL frontend: elaboration parsing, frontend selection, missing tool (exit 3), black-box stubs, constant clock selection, memories, event-schedule cross-check, agreement with Yosys |
| `test_multidomain_engine.py` | per-domain reset drive, `release_after`, cross-domain response, derived clocks, domain validation (live sby) |
| `test_ai_eval.py`, `test_p0_semantics.py` | AI eval corpus, P0 semantics |

### Live Q3AFORMAL qualification (default backend)

| Case | Expected | Observed |
|---|---|---|
| counter, ordered pipeline (`fv.py all`), human approval | PASS, proofs certificate-checked, activation witnessed | PASS: 4 PROVEN (`verify-pdr` checked), 4 COVERED; F02 DEMONSTRATED; F01 PARTIAL (REQ-002/REQ-007 not formalized) |
| counter, wrong contract | FAIL with a real reset-rooted VCD | PRP-REQ-004-02 FAIL; VCD at `formal/build/q3aformal/prp_req_004_02/trace.vcd` |
| counter, impossible trigger plus impossible assumption | VACUOUS_PASS / VACUOUS, run FAIL | PRP-VAC-01 VACUOUS_PASS, ASM-VAC-01 VACUOUS, ACT-VAC-01 PROVEN_UNREACHABLE |
| dual_clock (async resets, two clocks) | PASS on the event-mask profile | PASS: 4 PROVEN, 3 COVERED, all features DEMONSTRATED |
| q3aformal missing from `PATH` | exit 3, user decision, no result | exit 3, `BACKEND_UNAVAILABLE`, `backend_decision.json` |
| re-running `fv.py all` after approval | approval stays valid | stable `sva_digest` across runs |

Profile selection is automatic: `Q3A-P0-R0.9.1` for synchronous single-clock
designs, `Q3A-SAMPLED-VALUE-DEVELOPMENT` for `$rose/$stable`, and
`Q3A-FREE-EVENT-MASK-SYNTHESIS-DEVELOPMENT` for async reset, `disable iff` or
multiple clocks. It is recorded in each result under `q3aformal.profile`.

Reset model (q3aformal):
* Q3AFORMAL cannot constrain frame 0, so the reset is assumed monotonic (once
  released it stays released).
* Assertions are checked from the second sample.
* Covers and witnesses must start with the reset held for N samples.
* A counterexample that does not start from reset is re-checked from reset.

This is recorded in `result.reset_model`.

### Real-IP validation: VLSIT Timer (`015_Timer`, top `m_vlsit_timer`)

The spec-analysis flow was run on the 941-line Timer HDS and its RTL (10.7k
lines, including the 5.5k-line generated CSR).

The earlier skill produced 4 reset-value properties and marked 55 of 56
requirements not formalizable. The new flow gives:

* **78 spec points:** 30 formalizable, 23 partial, 25 not formalizable. Each has
  a reason and, where relevant, the missing information with its owner and a
  recommendation.
* **98 SVA properties on 8 targets:**
  * `m_vlsit_timer_counter`, with spec models for the active PERIOD and
    prescaler;
  * `m_vlsit_timer_capture_fifo`, with a 4-entry reference queue model;
  * `m_vlsit_timer_channel`, `m_vlsit_timer_pwm_input`,
    `m_vlsit_timer_input_filter`, `m_vlsit_timer_dma`;
  * `m_vlsit_timer_timing_stage` (64-bit profile);
  * the top level.

Pre-review run on SymbiYosys:

| Target | Result |
|---|---|
| counter | PASS: 7 PROVEN, 5 BMC_PASS, 15 COVERED |
| channel | PASS: 17 PROVEN, 2 BMC_PASS, 28 COVERED |
| pwm_input | PASS: 7 PROVEN, 3 BMC_PASS |
| input_filter | PASS: 1 PROVEN, 3 BMC_PASS |
| dma | PASS: 6 PROVEN, 3 BMC_PASS |
| capture_fifo | 2 FAIL (findings) |
| timing_stage | 1 FAIL (RTL bug) |
| top | 2 FAIL (spec ambiguity on which reset clears outputs/IRQ); both-reset variants pass |

Findings (confirmed on SymbiYosys, and by replay-validated Q3AFORMAL counterexamples):
* **RTL bug** in `m_vlsit_timer_timing_stage`: a low/high pair completing on an
  activation cycle is lost.
* **Spec/RTL discrepancy** in the capture FIFO: overrun is raised with free
  space, one cycle after a pop from full (the shared FIFO's full flag lags the
  read) and while a capture clear is busy.
* **Black boxes:** the synchronizer library cells were missing from the formal
  source set; now detected by `analyze`.

Q3AFORMAL (default backend) on the same targets:

| Target | Result |
|---|---|
| input_filter | PASS: 4 PROVEN |
| counter, pwm_input | PROVEN/BMC_PASS; checks that need the reset state are BMC_PASS, only 4 global steps from reset |
| capture_fifo, timing_stage | the same findings |
| channel | BMC_PASS at 5 steps. PDR finds invariants but its certificates exceed the tool's DRAT-checker limits, so nothing is reported PROVEN |
| dma | rejected: `m_vlsit_timer_dma.sv:286` packed select of an unpacked element (event-mask profile hard limit) |
| top | rejected: `m_vlsit_timer.sv:2056` arbiter loop exceeds the fixed expansion limit |

The DMA rejection could be avoided by an RTL rewrite (read the element into a
temporary, then slice it). No profile or flag lifts the top-level limit.
Use SymbiYosys for those targets until the tool accepts them.

### Q3AFORMAL RTL frontend qualification

The default RTL frontend is Q3AFORMAL (no Yosys). Compared with the Yosys
frontend on the same RTL:

| Design | Interface and modules | Clocks / resets | Crossings | Event-schedule cross-check |
|---|---|---|---|---|
| counter | same ports | same | none | AGREES (1 register) |
| dual_clock | same ports | same (2 clocks, 2 async resets) | same: 1 two_flop_sync | AGREES (4 registers) |
| cdc_handshake | same ports | same (async + sync reset) | same: 2 two_flop_sync, 1 handshake_data | AGREES (12 registers) |
| CDC fixture (`test_domains.py`) | - | same (3 clocks, sync reset) | same 6 classes | SKIPPED: Q3AFORMAL rejects a flop-driven async reset |
| Timer `m_vlsit_timer` | same ports and parameters on all 8 targets; same 20 modules | same: i_clk_timer / i_clk_apb, both resets traced through their synchronizers | same classes, files and directions; 380 vs 292 (per-signal graph, constant registers kept) | SKIPPED: `m_vlsit_timer.sv:2056` loop-size limit |

`fv.py analyze` on the Timer builds and validates all 8 targets with the
Q3AFORMAL frontend in about 10 s.

### Live multi-clock / multi-reset qualification

| Backend | Case | Observed |
|---|---|---|
| q3aformal | dual_clock (2 async clocks, 2 async resets) | PASS: 4 PROVEN, 3 COVERED; domains a/b CHECKED; all features DEMONSTRATED |
| q3aformal | dual_clock, cross-domain response i_req (a) -> o_ack (b) | window [1:4] PROVEN with activation reached; [1:3] and [1:2] FAIL with a reset-rooted VCD |
| q3aformal | cdc_handshake (async rst_a_n, sync rst_b, `release_after`) | PASS: 3 PROVEN, 2 BMC_PASS (reset-dependent properties are confirmed from reset to a bound), 2 COVERED |
| sby | dual_clock, contract and cross-domain [1:4] / [1:2] | PASS / FAIL; `multiclock on`; exact window boundaries ([4:4] passes, [1:3] fails) |
| sby | cdc_handshake without `release_after` | PRP-REQ-004-01 and PRP-REQ-005-01 FAIL: a reset-domain ordering bug (B's sync reset toggles the ack seen by A) |
| sby | cdc_handshake with `release_after` | PASS: 1 PROVEN, 4 BMC_PASS, 2 COVERED; A-to-B latency is exactly 4 clk_b edges |
| sby | cdc_handshake, "o_busy clears within 4 clk_a edges after o_valid" | FAIL: a latency counted in the wrong clock is refuted for fast clk_a |
| sby | derived clock (clk_div2 = clk_fast / 2) | holds with `divide_by: 2`; FAILs when declared asynchronous |
| yosys | any design with more than one clock | ERROR (refuses; does not mis-model) |
| structural | CDC classification fixture | unsynchronized, two_flop_sync, logic_before_sync, multi_bit_sync, sync-reset mux, async_reset_crossing all classified |

Q3AFORMAL limits for multi-domain designs:
* Derived clocks (`source`/`divide_by`) give `UNSUPPORTED_CONSTRUCT`; use
  SymbiYosys for them.
* Cross-domain responses are encoded with per-clock oracle logic, because the
  tool rejects multi-clock sequences.
* Properties that need the reset state are confirmed from reset only up to
  `event_bmc_frames` (default 16 global steps), so they report BMC_PASS.

### Live open-source backend qualification (Yosys + SBY)

| Backend | Case | Observed |
|---|---|---|
| Yosys | counter pass / fail contract | PASS / FAIL + cex |
| Yosys | dual_clock | ERROR "multi-clock not supported by yosys sat backend" (refuses, does not mis-model) |
| Yosys | drop-first-increment and sync-reset mutants, `--depth 3` | FAIL, FAIL, ERROR (depth too small) |
| SBY | counter pass / fail, unreachable cover, vacuous assume | PASS; FAIL; NOT_REACHED_WITHIN_BOUND; VACUOUS (run FAIL) |
| SBY | dual_clock with a cross-domain mutant | `multiclock on`; mutant not PROVEN |

**Not qualified live:** VC Formal/commercial backends (no license or
environment).

### Known limitations / gaps

* q3aformal covers and activation are searched within N+W samples after reset
  (W = max(32, 2·depth), at most 256). A reset re-asserted mid-trace is not
  checked under the default monotonic reset model.
* A q3aformal checker may only use DUT ports. Inout and unpacked-array ports
  give `UNSUPPORTED_CONSTRUCT`.
* Liveness (`dev-check-liveness`), composition, equivalence, `prove-batch` and
  mutation coverage are not wired yet.
* The committed counter baseline predates the activation covers. The first
  run reports the ACT covers as new and changed items, then the baseline is
  updated intentionally.

## Historical evidence (not current signoff)

### AXI4 SRAM controller (real design, historical)

Source design: `examples/axi4_sram_ctrl/` in `VLSIT_Q3TUI_ASIC_AI_FLOW` (Q3TUI example project). The formal inputs were built with an earlier four-step flow in a separate working copy; this run is evidence that the engine scales, not a validation of the current extraction/AI/review/signoff behavior.

Configuration: `PARA_DATA_WD=32`, `PARA_ADDR_WD=32`, `PARA_ID_WD=4`, `PARA_LEN_WD=8`, `PARA_FIFO_DEPTH=8`, `PARA_NUM_BANKS=1`, top `m_vlsi_axi4_sram`, depth 12.

| Metric | Result |
|---|---:|
| Requirements | 66 |
| Properties | 19 |
| Proven | 5 |
| BMC pass (not proven) | 9 |
| Covered | 2 |
| Assumptions satisfiable | 3 |
| Partially formalized requirements | 8 |
| Failed / errors / timeouts | 0 / 0 / 0 |
| Features (all `WARN`) | 15 |
| Overall | `PASS` (historical run) |
| Runtime (jobs 4) | ~53 s |

This historical record should not be used as evidence for current P0-P3 signoff semantics without re-running under the current skill version.
