"""Soundness regression tests for the deterministic formal-sva engine.

Every live test is built from a bug mutant that an earlier version of the
engine reported as PASS/PROVEN.  Each mutant must now FAIL, ERROR or be
flagged.  Unit tests need no external tool; live tests are skipped when
Yosys (or SymbiYosys) is not installed.

    python3 -m unittest tests.test_soundness -v
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))

from fv_common import normalize_text  # noqa: E402
from fv_contract import _section_span  # noqa: E402
from fv_regress import _change, _is_blocking, _rank, compare  # noqa: E402
from fv_render import (  # noqa: E402
    _activation_uses_history,
    _sva_body,
    activation_covers,
    depth_error,
    is_multiclock,
    min_depth,
    reset_plan_mode,
)

COUNTER = SKILL / "examples" / "counter"
DUAL_CLOCK = SKILL / "examples" / "dual_clock"

COUNTER_DESIGN = {
    "name": "counter", "top": "counter",
    "clock": {"signal": "i_clk", "edge": "posedge"},
    "reset": {"signal": "i_rst_n", "active": "low", "kind": "async", "cycles": 2},
    "parameters": {"WIDTH": 4},
}

DROP_FIRST_INCREMENT = """module counter #(
  parameter int WIDTH = 4
) (
  input  logic             i_clk,
  input  logic             i_rst_n,
  input  logic             i_inc,
  output logic [WIDTH-1:0] q
);
  logic first;
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) first <= 1'b1; else first <= 1'b0;
  end
  // BUG: an increment on the first cycle after reset is dropped.
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) q <= '0;
    else if (i_inc && !first) q <= q + 1'b1;
  end
endmodule
"""

SYNC_RESET = """module counter #(
  parameter int WIDTH = 4
) (
  input  logic             i_clk,
  input  logic             i_rst_n,
  input  logic             i_inc,
  output logic [WIDTH-1:0] q
);
  // Synchronous reset: q is cleared one edge after reset is sampled.
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) q <= '0;
    else if (i_inc) q <= q + 1'b1;
  end
endmodule
"""

ADD_TWO = """module counter #(
  parameter int WIDTH = 4
) (
  input  logic             i_clk,
  input  logic             i_rst_n,
  input  logic             i_inc,
  output logic [WIDTH-1:0] q
);
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) q <= '0;
    else if (i_inc) q <= q + 2;
  end
endmodule
"""


def _has(tool: str) -> bool:
    return shutil.which(tool) is not None


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["FV_ALLOW_MISSING_SVA_APPROVAL"] = "1"
    return subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(cwd),
                          capture_output=True, text=True, env=env, timeout=900)


def _copy(src: Path, tmp: Path) -> Path:
    dst = tmp / src.name
    shutil.copytree(src, dst)
    # Start from a clean build tree: stale traces are a separate test.
    shutil.rmtree(dst / "formal" / "build", ignore_errors=True)
    return dst


def _results(proj: Path) -> dict[str, dict]:
    doc = json.loads((proj / "formal" / "results" / "formal_results.json").read_text())
    return {p["id"]: p for p in doc["properties"]}


def _contract_path(proj: Path) -> Path:
    return proj / "formal" / "schemas" / "formal_contract.json"


def _add_property(proj: Path, base_id: str, **fields) -> None:
    path = _contract_path(proj)
    contract = json.loads(path.read_text())
    base = next(p for p in contract["properties"] if p["id"] == base_id)
    prop = {k: v for k, v in base.items() if k not in ("obligation", "intent", "proof")}
    prop.update(fields)
    contract["properties"].append(prop)
    path.write_text(json.dumps(contract, indent=2))


def _set_rtl(proj: Path, text: str, name: str = "counter.sv") -> None:
    (proj / "src" / "rtl" / name).write_text(text)


def _run(proj: Path, backend: str, *extra: str) -> subprocess.CompletedProcess:
    design = proj / "formal" / "design.json"
    prep = _cli("prepare", "--design", str(design), "--quiet", cwd=proj)
    assert prep.returncode == 0, prep.stdout + prep.stderr
    return _cli("run", "--design", str(design), "--backend", backend, "--no-review",
                "--jobs", "2", *extra, cwd=proj)


# -- unit tests (no tools) -----------------------------------------------------------------------

class HistoryGatingTests(unittest.TestCase):
    def test_prev_in_consequent_does_not_gate_the_trigger(self) -> None:
        prop = {"id": "P", "kind": "next", "role": "assert",
                "trigger": "i_inc && q != 4'd15", "expr": "q == prev(q) + 4'd1"}
        self.assertFalse(_activation_uses_history(prop))
        body = "\n".join(_sva_body(prop, COUNTER_DESIGN))
        self.assertNotIn("fv_past_valid", body)
        self.assertNotIn("$past(1'b1)", body)
        self.assertIn("$past(q)", body)

    def test_history_in_trigger_uses_explicit_past_valid(self) -> None:
        prop = {"id": "P", "kind": "next", "role": "assert",
                "trigger": "rose(i_inc)", "expr": "q != 4'd0"}
        self.assertTrue(_activation_uses_history(prop))
        body = "\n".join(_sva_body(prop, COUNTER_DESIGN))
        self.assertIn("fv_past_valid_i_clk_p", body)
        self.assertIn("$past(i_rst_n)", body)
        self.assertNotIn("$past(1'b1)", body)

    def test_sync_reset_value_is_checked_one_edge_after_reset(self) -> None:
        design = json.loads(json.dumps(COUNTER_DESIGN))
        design["reset"]["kind"] = "sync"
        prop = {"id": "P", "kind": "reset_value", "role": "assert", "expr": "q == 4'd0"}
        body = "\n".join(_sva_body(prop, design))
        self.assertIn("$past(!i_rst_n)", body)
        self.assertIn("fv_past_valid", body)
        async_body = "\n".join(_sva_body(prop, COUNTER_DESIGN))
        self.assertNotIn("$past", async_body)


class ActivationWindowTests(unittest.TestCase):
    """The activation cover must show an attempt that the bound does not cut off."""

    PROPS = [
        {"id": "PRP-W-01", "kind": "next", "role": "assert", "trigger": "i_inc", "expr": "q != 4'd0"},
        {"id": "PRP-W-02", "kind": "response", "role": "assert", "trigger": "i_inc",
         "response": "q == 4'd0", "min_delay": 1, "max_delay": 3},
        {"id": "PRP-W-03", "kind": "always", "role": "assert", "when": "i_inc", "expr": "q != 4'd9"},
    ]

    def test_window_per_kind_in_sva_and_depth(self) -> None:
        aux, _matched = activation_covers(self.PROPS, COUNTER_DESIGN)
        by = {c["activates"]: c for c in aux}
        self.assertEqual([by[p].get("window", 0) for p in ("PRP-W-01", "PRP-W-02", "PRP-W-03")],
                         [1, 3, 0])
        self.assertIn("(i_inc) ##3 1'b1", "\n".join(_sva_body(by["PRP-W-02"], COUNTER_DESIGN)))
        self.assertNotIn("##", "\n".join(_sva_body(by["PRP-W-03"], COUNTER_DESIGN)))
        self.assertEqual(min_depth(by["PRP-W-02"], 2) - min_depth(by["PRP-W-03"], 2), 3)

    def test_monitor_delays_the_cover_by_the_window(self) -> None:
        from fv_render import _cover_monitor
        aux, _matched = activation_covers(self.PROPS[1:2], COUNTER_DESIGN)
        ports = [{"name": n, "direction": "input", "dims": [], "width": 1}
                 for n in ("i_clk", "i_rst_n", "i_inc")]
        ports.append({"name": "q", "direction": "output", "dims": ["[3:0]"], "width": 4})
        mon = _cover_monitor(aux[0], COUNTER_DESIGN, {"top": "counter", "ports": ports,
                                                      "parameters": {}}, "fv_mon", "cover")
        self.assertIn("fv_cov_d1 <=", mon)
        self.assertIn("fv_cov_d3 <= fv_cov_d2 &&", mon)
        self.assertIn("assign fv_cover = (fv_armed) && fv_cov_d3;", mon)


class ActionSeverityTests(unittest.TestCase):
    def test_action_block_follows_severity(self) -> None:
        from fv_render import _sva_checker
        ports = [{"name": n, "direction": "input", "dims": [], "width": 1}
                 for n in ("i_clk", "i_rst_n", "i_inc")]
        ports.append({"name": "q", "direction": "output", "dims": ["[3:0]"], "width": 4})
        iface = {"top": "counter", "ports": ports, "parameters": {}}
        props = [{"id": f"P{i}", "kind": "always", "role": "assert", "expr": "q != 4'd9",
                  "title": "t", **({"severity": sev} if sev else {})}
                 for i, sev in enumerate((None, "error", "warning", "info"))]
        text = _sva_checker(props, COUNTER_DESIGN, iface)
        self.assertIn('else $error("formal-sva: P0 failed")', text)
        self.assertIn('else $error("formal-sva: P1 failed")', text)
        self.assertIn('else $warning("formal-sva: P2 failed")', text)
        self.assertIn('else $info("formal-sva: P3 failed")', text)


class DepthRuleTests(unittest.TestCase):
    def test_min_depth_per_kind(self) -> None:
        self.assertEqual(min_depth({"kind": "always", "role": "assert"}, 2), 3)
        self.assertEqual(min_depth({"kind": "next", "role": "assert", "trigger": "a"}, 2), 4)
        self.assertEqual(min_depth({"kind": "response", "role": "assert", "trigger": "a",
                                    "max_delay": 5}, 2), 8)
        self.assertEqual(min_depth({"kind": "stability", "role": "assert", "trigger": "a",
                                    "cycles": 3}, 2), 6)
        self.assertEqual(min_depth({"kind": "next", "role": "assert",
                                    "trigger": "rose(a)"}, 2), 5)
        self.assertIsNotNone(depth_error({"id": "P", "kind": "next", "role": "assert",
                                          "trigger": "a"}, 3, 2))
        self.assertIsNone(depth_error({"id": "P", "kind": "next", "role": "assert",
                                       "trigger": "a"}, 4, 2))


class ResetPlanAndClockTests(unittest.TestCase):
    def test_reset_plan_modes(self) -> None:
        self.assertEqual(reset_plan_mode({}), "free")
        self.assertEqual(reset_plan_mode({"reset_plan": "initial_only"}), "initial_only")
        self.assertEqual(reset_plan_mode({"reset_plan": {"mode": "free"}}), "free")
        self.assertEqual(reset_plan_mode({"reset_plan": [{"name": "cold", "mode": "initial_only"}]}),
                         "initial_only")
        self.assertEqual(reset_plan_mode({"reset_plan": [{"name": "cold_reset"}]}), "free")
        with self.assertRaises(Exception):
            reset_plan_mode({"reset_plan": "sometimes"})

    def test_multiclock_detection(self) -> None:
        self.assertFalse(is_multiclock(COUNTER_DESIGN))
        design = dict(COUNTER_DESIGN, clocks=[{"name": "a", "signal": "clk_a"},
                                              {"name": "b", "signal": "clk_b"}])
        self.assertTrue(is_multiclock(design))


class ActivationCoverTests(unittest.TestCase):
    def test_aux_cover_shape_and_explicit_match(self) -> None:
        props = [
            {"id": "PRP-REQ-003-01", "req": "REQ-003", "kind": "next", "role": "assert",
             "trigger": "i_inc && q != 4'd15", "expr": "q == prev(q) + 4'd1"},
            {"id": "PRP-REQ-007-01", "req": "REQ-007", "kind": "always", "role": "assert",
             "when": "i_inc", "expr": "1'b1 == 1'b1"},
            {"id": "PRP-REQ-008-01", "req": "REQ-008", "kind": "always", "role": "assert",
             "expr": "q <= 4'd15"},
            {"id": "COV-REQ-007-01", "req": "REQ-007", "kind": "cover", "role": "cover",
             "expr": "i_inc"},
        ]
        aux, matched = activation_covers(props, COUNTER_DESIGN)
        self.assertEqual([c["id"] for c in aux], ["ACT-REQ-003-01"])
        cov = aux[0]
        self.assertEqual(cov["role"], "cover")
        self.assertEqual(cov["kind"], "cover")
        self.assertEqual(cov["severity"], "error")
        self.assertTrue(cov["auto"])
        self.assertEqual(cov["activates"], "PRP-REQ-003-01")
        self.assertEqual(cov["req"], "REQ-003")
        self.assertEqual(matched, {"PRP-REQ-007-01": "COV-REQ-007-01"})


class EvidenceTests(unittest.TestCase):
    SPEC = (COUNTER / "spec" / "spec.md").read_text()

    def test_section_resolution_is_exact(self) -> None:
        for loose in ("Specification", "Counter", "e", "Block", "Count", "5.21", "1.1"):
            self.assertFalse(_section_span(self.SPEC, loose)[2], loose)
        # A bare section number matches that heading's number exactly.
        self.assertEqual(_section_span(self.SPEC, "5.2")[:2],
                         _section_span(self.SPEC, "5.2 Counting")[:2])
        # The heading title without its number is accepted only when unique.
        self.assertEqual(_section_span(self.SPEC, "Counting")[:2],
                         _section_span(self.SPEC, "5.2 Counting")[:2])
        self.assertTrue(_section_span(self.SPEC, "5.1 Reset")[2])
        self.assertTrue(_section_span(self.SPEC, "6 Notes and Open Items")[2])
        start, end, ok = _section_span(self.SPEC, "5.2 Counting")
        self.assertTrue(ok)
        self.assertLess(end - start, 20)

    def test_normalization_keeps_operators(self) -> None:
        self.assertNotIn(normalize_text("count is = 5 when o valid"),
                         normalize_text("the count is >= 5 when o_valid"))
        self.assertEqual(normalize_text("**While** `i_rst_n` is *low*"),
                         "while i_rst_n is low")
        self.assertIn(normalize_text("a * b"), normalize_text("x = a * b;"))


class RegressionRankTests(unittest.TestCase):
    def test_vacuous_pass_is_weaker_than_bmc_pass_and_blocks(self) -> None:
        self.assertGreater(_rank("VACUOUS_PASS"), _rank("BMC_PASS"))
        self.assertLess(_rank("VACUOUS_PASS"), _rank("FAIL"))
        change = _change({"status": "BMC_PASS", "semantic": {}}, {"status": "VACUOUS_PASS", "semantic": {}})
        self.assertEqual(change, "REGRESSION")
        self.assertTrue(_is_blocking(change, "VACUOUS_PASS", "error"))
        self.assertTrue(_is_blocking("UNCHANGED", "VACUOUS_PASS", "error"))

    def test_effective_depth_or_backend_change_is_not_unchanged(self) -> None:
        base = {"status": "BMC_PASS", "semantic": {"kind": "next"},
                "run_config": {"effective_depth": 8, "backend": "yosys", "engine": "sat"}}
        cur = {"status": "BMC_PASS", "semantic": {"kind": "next"}, "effective_depth": 3,
               "engine": "sat", "config": {"backend": "yosys", "depth": 3}}
        self.assertEqual(_change(base, cur), "CHANGED")
        cur2 = dict(cur, effective_depth=8, config={"backend": "symbiyosys", "depth": 8},
                    engine="smtbmc")
        self.assertEqual(_change(base, cur2), "CHANGED")
        cur3 = dict(cur, effective_depth=8, config={"backend": "yosys", "depth": 8})
        self.assertEqual(_change(base, cur3), "UNCHANGED")

    def test_response_window_widening_is_a_regression(self) -> None:
        base = {"status": "PROVEN", "semantic": {"kind": "response", "role": "assert",
                                                 "trigger": "a", "response": "b",
                                                 "min_delay": 1, "max_delay": 2}}
        cur = {"status": "PROVEN", "semantic": {"kind": "response", "role": "assert",
                                                "trigger": "a", "response": "b",
                                                "min_delay": 1, "max_delay": 9}}
        self.assertEqual(_change(base, cur), "REGRESSION")

    def test_removed_error_property_fails_comparison(self) -> None:
        baseline = {"properties": {"P1": {"status": "PROVEN", "severity": "error", "semantic": {}},
                                   "P2": {"status": "PROVEN", "severity": "error", "semantic": {}}},
                    "requirements": {}, "features": {}}
        results = {"summary": {"overall": "PASS", "statuses": {"PROVEN": 1}},
                   "properties": [{"id": "P1", "status": "PROVEN", "severity": "error"}],
                   "requirements": [], "features": []}
        self.assertEqual(compare(results, baseline)["overall"], "FAIL")


class WaveformTests(unittest.TestCase):
    def test_synthetic_marker_bus_width_and_exact_dir_match(self) -> None:
        from fv_common import load_manifest
        from fv_waveform import generate_for_results

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for d in ("results", "build", "reports", "schemas"):
                (root / "formal" / d).mkdir(parents=True)
            (root / "formal" / "design.json").write_text(json.dumps({
                "schema_version": "1.0", "name": "d", "top": "d",
                "paths": {"results": "formal/results/formal_results.json",
                          "build": "formal/build", "reports": "formal/reports",
                          "interface": "formal/schemas/design_interface.json"}}))
            (root / "formal" / "schemas" / "design_interface.json").write_text(json.dumps({
                "ports": [{"name": "clk", "width": 1}, {"name": "rst_n", "width": 1},
                          {"name": "q", "width": 4}]}))
            manifest = load_manifest(root / "formal" / "design.json")
            # A trace of PRP-0011 must never be used for PRP-001 (old substring match).
            other = root / "formal" / "build" / "sat" / "prp_0011"
            other.mkdir(parents=True)
            (other / "trace.vcd").write_text(
                "$scope module t $end\n$var wire 1 ! clk $end\n$upscope $end\n"
                "$enddefinitions $end\n#0\n0!\n")
            q3a = root / "formal" / "build" / "q3aformal" / "COV-001"
            q3a.mkdir(parents=True)
            (q3a / "trace.vcd").write_text(
                "$scope module t $end\n$var wire 1 ! clk $end\n$upscope $end\n"
                "$enddefinitions $end\n#0\n0!\n#1\n1!\n")
            results = {"properties": [
                {"id": "PRP-001", "status": "PROVEN", "kind": "always", "role": "assert",
                 "expr": "q == 4'd0", "config": {"backend": "yosys", "backend_kind": "yosys"}},
                {"id": "COV-001", "status": "COVERED", "kind": "cover", "role": "cover",
                 "config": {"backend": "q3aformal", "backend_kind": "q3aformal"}},
            ]}
            out = generate_for_results(manifest, results)
            arts = {a["property"]: a for a in out["artifacts"]}
            self.assertEqual(arts["PRP-001"]["vcd_kind"], "synthetic_no_trace")
            self.assertEqual(arts["COV-001"]["vcd_kind"], "trace")
            waves = root / "formal" / "reports" / "waveforms"
            vcd = (waves / "PRP-001.vcd").read_text()
            self.assertTrue(vcd.startswith("$comment SYNTHETIC - NOT A VERIFICATION TRACE $end"))
            self.assertIn("$var wire 4 ", vcd)
            self.assertIn("SYNTHETIC", (waves / "PRP-001.gtkw").read_text())
            self.assertNotIn("SYNTHETIC", (waves / "COV-001.gtkw").read_text())


class RenderDeterminismTests(unittest.TestCase):
    def test_counter_harness_has_activation_covers_and_is_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            design = proj / "formal" / "design.json"
            gen = proj / "formal" / "src" / "generated"

            def snapshot() -> dict[str, str]:
                r = _cli("render", "--design", str(design), "--quiet", cwd=proj)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                        for p in sorted(gen.iterdir()) if p.is_file()}

            first = snapshot()
            second = snapshot()
            self.assertEqual(first, second)
            harness = json.loads((gen / "fv_manifest.json").read_text())
            props = {p["id"]: p for p in harness["properties"]}
            act = [p for p in props.values() if p["id"].startswith("ACT-")]
            self.assertTrue(act)
            for cov in act:
                self.assertTrue(cov["auto"])
                self.assertEqual(cov["role"], "cover")
                self.assertEqual(cov["severity"], "error")
                self.assertEqual(props[cov["activates"]]["activated_by"], cov["id"])
            self.assertIn("ACT-REQ-003-01", props)
            sva = (gen / "fv_sva_checker.sv").read_text()
            self.assertIn("auto activation witness for PRP-REQ-003-01", sva)
            self.assertNotIn("$past(1'b1)", sva)
            self.assertEqual(harness["formal"]["reset_plan"], "free")


# -- live mutants --------------------------------------------------------------------------------

@unittest.skipUnless(_has("yosys"), "yosys required")
class LiveMutantTests(unittest.TestCase):
    def test_dropped_first_increment_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _set_rtl(proj, DROP_FIRST_INCREMENT)
            _run(proj, "yosys", "--property", "PRP-REQ-003-01")
            self.assertEqual(_results(proj)["PRP-REQ-003-01"]["status"], "FAIL")

    def test_sync_reset_always_property_fails_under_free_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _set_rtl(proj, SYNC_RESET)
            _add_property(proj, "PRP-REQ-001-01", id="PRP-REQ-001-02", kind="always",
                          when="!i_rst_n", expr="q == 4'd0", disable_reset=False,
                          title="q is zero whenever reset is low (always form)")
            _run(proj, "yosys", "--property", "PRP-REQ-001-02")
            self.assertEqual(_results(proj)["PRP-REQ-001-02"]["status"], "FAIL")

    def test_initial_only_reset_plan_is_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _set_rtl(proj, SYNC_RESET)
            _add_property(proj, "PRP-REQ-001-01", id="PRP-REQ-001-02", kind="always",
                          when="!i_rst_n", expr="q == 4'd0", disable_reset=False,
                          title="q is zero whenever reset is low (always form)")
            path = _contract_path(proj)
            contract = json.loads(path.read_text())
            contract.setdefault("scope", {})["reset_plan"] = "initial_only"
            path.write_text(json.dumps(contract, indent=2))
            _run(proj, "yosys", "--property", "PRP-REQ-001-02", "--no-induction")
            # Reset is applied once, so the mid-run sync-reset bug is out of scope.
            self.assertEqual(_results(proj)["PRP-REQ-001-02"]["status"], "BMC_PASS")

    def test_depth_override_below_minimum_is_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _set_rtl(proj, ADD_TWO)
            design = proj / "formal" / "design.json"
            _run(proj, "yosys", "--property", "PRP-REQ-003-01")  # renders the harness
            r = _cli("run", "--design", str(design), "--backend", "yosys", "--no-review",
                     "--depth", "3", "--no-induction", "--property", "PRP-REQ-003-01", cwd=proj)
            self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
            res = _results(proj)["PRP-REQ-003-01"]
            self.assertEqual(res["status"], "ERROR")
            self.assertEqual(res["effective_depth"], 3)
            self.assertIn("too small", res["error"])

    def test_impossible_trigger_activation_cover_not_reached(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _add_property(proj, "PRP-REQ-003-01", id="PRP-REQ-003-02",
                          trigger="i_inc && !i_inc",
                          title="impossible trigger keeps q (vacuity mutant)")
            _run(proj, "yosys", "--property", "PRP-REQ-003-02", "--property", "ACT-REQ-003-02")
            res = _results(proj)
            self.assertIn(res["PRP-REQ-003-02"]["status"], ("PROVEN", "BMC_PASS", "VACUOUS_PASS"))
            self.assertIn(res["ACT-REQ-003-02"]["status"],
                          ("NOT_REACHED_WITHIN_BOUND", "UNREACHABLE"))

    def test_stale_trace_is_not_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _set_rtl(proj, ADD_TWO)
            _run(proj, "yosys", "--property", "PRP-REQ-003-01")
            self.assertEqual(_results(proj)["PRP-REQ-003-01"]["status"], "FAIL")
            shutil.copy(COUNTER / "src" / "rtl" / "counter.sv", proj / "src" / "rtl" / "counter.sv")
            _run(proj, "yosys", "--property", "PRP-REQ-003-01")
            res = _results(proj)["PRP-REQ-003-01"]
            self.assertEqual(res["status"], "PROVEN")
            build = proj / "formal" / "build" / "sat" / "prp_req_003_01"
            self.assertFalse((build / "trace.vcd").exists())
            r = _cli("waveforms", "--design", str(proj / "formal" / "design.json"), "--json",
                     cwd=proj)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            art = next(a for a in json.loads(r.stdout)["artifacts"]
                       if a["property"] == "PRP-REQ-003-01")
            self.assertNotEqual(art.get("trace_kind"), "trace")
            self.assertNotEqual(art.get("trace_kind"), "counterexample")

    def test_yosys_refuses_multiclock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(DUAL_CLOCK, Path(tmp))
            _run(proj, "yosys", "--property", "PRP-REQ-002-01")
            res = _results(proj)["PRP-REQ-002-01"]
            self.assertEqual(res["status"], "ERROR")
            self.assertIn("multi-clock not supported by yosys sat backend", res["error"])


@unittest.skipUnless(_has("yosys") and _has("sby"), "yosys and sby required")
class LiveSbyMutantTests(unittest.TestCase):
    def test_cross_domain_property_not_proven_with_independent_clocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(DUAL_CLOCK, Path(tmp))
            _add_property(proj, "PRP-REQ-002-01", id="PRP-REQ-002-02", clock="clk_b",
                          reset="rst_b", trigger="i_req && !dbg_req_a && rst_a_n",
                          expr="dbg_req_a || !rst_a_n",
                          title="cross-domain: clk_b edge implies clk_a captured request")
            _run(proj, "symbiyosys", "--property", "PRP-REQ-002-02")
            self.assertNotIn(_results(proj)["PRP-REQ-002-02"]["status"], ("PROVEN", "BMC_PASS"))
            sby = (proj / "formal" / "build" / "sby" / "prp_req_002_02" / "bmc.sby").read_text()
            self.assertIn("multiclock on", sby)

    def test_sync_reset_always_property_fails_on_sby(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy(COUNTER, Path(tmp))
            _set_rtl(proj, SYNC_RESET)
            _add_property(proj, "PRP-REQ-001-01", id="PRP-REQ-001-02", kind="always",
                          when="!i_rst_n", expr="q == 4'd0", disable_reset=False,
                          title="q is zero whenever reset is low (always form)")
            _run(proj, "symbiyosys", "--property", "PRP-REQ-001-02")
            self.assertEqual(_results(proj)["PRP-REQ-001-02"]["status"], "FAIL")


if __name__ == "__main__":
    unittest.main()
