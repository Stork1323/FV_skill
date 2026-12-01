"""Bound adequacy (required_depth), mutation testing, CDC synchronizer recognition,
partial re-runs with progress."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SKILL / "tests"))

from fv_analysis import bound_assess  # noqa: E402
from fv_mutate import candidates, select  # noqa: E402
import test_analysis as ta  # noqa: E402

HAS_YOSYS = shutil.which("yosys") is not None
COUNTER_RTL = (SKILL / "examples" / "counter" / "src" / "rtl" / "counter.sv").read_text()


class BoundTests(unittest.TestCase):
    def _assess(self, depth, req=None, clocks=1, kind="always"):
        t = {"id": "t", "reset": {"cycles": 2}}
        if req:
            t["required_depth"] = req
        if clocks > 1:
            t["clocks"] = [{"name": f"c{i}"} for i in range(clocks)]
        analysis = {"targets": [t], "items": [{"target": "t", "properties": [
            {"id": "P", "kind": kind, "role": "assert"}]}]}
        props = [{"id": "P", "target": "t", "status": "BMC_PASS", "depth": depth}]
        bound_assess(analysis, props)
        return props[0]["bound"]

    def test_verdicts(self) -> None:
        self.assertEqual(self._assess(16, 12)["verdict"], "SUFFICIENT")
        self.assertEqual(self._assess(10, 12)["verdict"], "SHORT")
        self.assertEqual(self._assess(16)["verdict"], "UNDECLARED")
        self.assertEqual(self._assess(2)["verdict"], "BELOW_FLOOR")

    def test_multi_clock_scales_the_requirement(self) -> None:
        b = self._assess(20, 12, clocks=2)
        self.assertEqual(b["required"], 24)
        self.assertEqual(b["verdict"], "SHORT")
        self.assertEqual(b["unit"], "global steps")


class MutantGenerationTests(unittest.TestCase):
    def test_operators_and_reset_conditions(self) -> None:
        cands = candidates(COUNTER_RTL, "counter")
        ops = {c["op"] for c in cands}
        self.assertIn("arith", ops)
        self.assertIn("const_flip", ops)
        self.assertIn("cond_neg", ops)
        # an inverted reset branch is not legal RTL: never generated
        self.assertFalse(any("rst" in c["old"] for c in cands if c["op"] == "cond_neg"))
        for c in cands:
            self.assertEqual(COUNTER_RTL[c["start"]:c["end"]], c["old"])

    def test_select_round_robin(self) -> None:
        cands = candidates(COUNTER_RTL, "counter")
        picked = select(cands, 2)
        self.assertEqual(len(picked), 2)
        self.assertEqual(len({c["op"] for c in picked}), 2)


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class FlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.project = ta._project(Path(self.tmp.name))
        self.design = str(self.project / "formal" / "design.json")
        (self.project / "formal" / "spec" / "spec_analysis.json").write_text(
            json.dumps(ta._analysis(self.project), indent=2))
        rc, out, err = ta._cli("analyze", "--design", self.design, "--run", "--backend", "yosys")
        self.assertEqual(rc, 0, out + err)
        self.out = out

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_progress_and_partial_rerun(self) -> None:
        self.assertIn("counter: PRP-INC-01", self.out)
        rc, out, err = ta._cli("analyze", "--design", self.design, "--run", "--backend", "yosys",
                               "--property", "PRP-RST-01")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("PRP-RST-01", out)
        self.assertNotIn("counter: PRP-INC-01", out)        # not re-run ...
        res = json.loads((self.project / "formal" / "targets" / "counter" / "formal" / "results"
                          / "formal_results.json").read_text())
        ids = {p["id"]: p for p in res["properties"]}
        self.assertIn("PRP-INC-01", ids)                     # ... but its result is kept
        self.assertTrue(ids["PRP-INC-01"].get("carried_over"))

    def test_mutation_kills_and_reports(self) -> None:
        rc, out, err = ta._cli("mutate", "--design", self.design, "--max-mutants", "6")
        self.assertEqual(rc, 0, out + err)
        doc = json.loads((self.project / "formal" / "reports" / "mutation.json").read_text())
        self.assertGreater(doc["summary"]["killed"], 0)
        summary = (self.project / "formal" / "reports" / "summary.md").read_text()
        self.assertIn("SVA strength (mutation)", summary)
        self.assertIn("mutation.md", summary)


SYNC_RTL = """
module sync2 (input logic clk, input logic rst_n, input logic d, output logic q);
  logic [1:0] reg_chain;
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) reg_chain <= '0; else reg_chain <= {reg_chain[0], d};
  assign q = reg_chain[1];
endmodule
module top (input logic clk_a, input logic rst_a_n, input logic clk_b, input logic rst_b_n,
            input logic i_d, output logic o_q);
  logic src;
  always_ff @(posedge clk_a or negedge rst_a_n) if (!rst_a_n) src <= 1'b0; else src <= i_d;
  logic s;
  sync2 u_sync (.clk(clk_b), .rst_n(rst_b_n), .d(src), .q(s));
  always_ff @(posedge clk_b or negedge rst_b_n) if (!rst_b_n) o_q <= 1'b0; else o_q <= s;
endmodule
"""


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class CdcTests(unittest.TestCase):
    def test_vector_shift_register_is_a_synchronizer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "rtl").mkdir()
            (tmp / "rtl" / "top.sv").write_text(SYNC_RTL)
            (tmp / "spec.md").write_text("# Spec\n\nThe output shall follow the input.\n")
            rc, out, err = ta._cli("init", "--project", str(tmp / "p"), "--top", "top", "--frontend", "yosys",
                                   "--spec", str(tmp / "spec.md"), "--rtl", str(tmp / "rtl" / "top.sv"))
            self.assertEqual(rc, 0, out + err)
            from fv_common import load_manifest
            from fv_domains import analyze
            doc = analyze(load_manifest(tmp / "p" / "formal" / "design.json"), write=False)
            classes = {x["class"] for x in doc["crossings"]}
            self.assertEqual(doc["summary"]["unsafe"], 0, doc["crossings"])
            self.assertIn("two_flop_sync", classes)


if __name__ == "__main__":
    unittest.main()
