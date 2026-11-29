"""Structural clock/reset-domain analysis, CDC classification, init inference and
per-domain coverage tests."""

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

from fv_coverage import contract_gaps, domain_coverage  # noqa: E402
from fv_domains import analyze_module, netlist, suggested_design, yosys_netlist  # noqa: E402
from fv_handoff import build as build_handoff  # noqa: E402
from fv_tools import executable, frontend_config  # noqa: E402

HAS_YOSYS = shutil.which("yosys") is not None
HAS_Q3A = executable(frontend_config({})) is not None

CDC_RTL = r"""
module cdc_mix (
  input  logic clk_a, input logic rst_a_n,
  input  logic clk_b, input logic rst_b_n,
  input  logic clk_c, input logic rst_c,
  input  logic d_a, input logic e_a,
  input  logic [3:0] bus_a,
  output logic y_unsync, output logic y_sync, output logic y_logic,
  output logic [3:0] y_bus, output logic y_c, output logic y_rdc
);
  logic a1, a2, ab;            // domain A sources
  logic [3:0] bus_q;
  always_ff @(posedge clk_a or negedge rst_a_n)
    if (!rst_a_n) begin a1 <= 0; a2 <= 0; ab <= 0; bus_q <= 0; end
    else begin a1 <= d_a; a2 <= e_a; ab <= d_a ^ e_a; bus_q <= bus_a; end

  // Domain B: single-flop (unsynchronized) capture used by logic.
  logic u1;
  always_ff @(posedge clk_b or negedge rst_b_n)
    if (!rst_b_n) u1 <= 0; else u1 <= a1;
  assign y_unsync = u1 & d_a;

  // Domain B: proper two-flop synchronizer.
  logic s1, s2;
  always_ff @(posedge clk_b or negedge rst_b_n)
    if (!rst_b_n) begin s1 <= 0; s2 <= 0; end else begin s1 <= a1; s2 <= s1; end
  assign y_sync = s2;

  // Domain B: logic of two source bits before a two-flop synchronizer.
  logic l1, l2;
  always_ff @(posedge clk_b or negedge rst_b_n)
    if (!rst_b_n) begin l1 <= 0; l2 <= 0; end else begin l1 <= a1 & a2; l2 <= l1; end
  assign y_logic = l2;

  // Domain B: multi-bit bus through a two-flop synchronizer (coherency hazard).
  logic [3:0] b1, b2;
  always_ff @(posedge clk_b or negedge rst_b_n)
    if (!rst_b_n) begin b1 <= 0; b2 <= 0; end else begin b1 <= bus_q; b2 <= b1; end
  assign y_bus = b2;

  // Domain C: synchronous active-high reset; sync-reset mux before a synchronizer is fine.
  logic c1, c2;
  always_ff @(posedge clk_c)
    if (rst_c) begin c1 <= 0; c2 <= 0; end else begin c1 <= ab; c2 <= c1; end
  assign y_c = c2;

  // Async reset of a domain-B flop driven by a domain-A flop (reset-domain crossing).
  logic r1;
  always_ff @(posedge clk_b or posedge a2)
    if (a2) r1 <= 0; else r1 <= d_a;
  assign y_rdc = r1;
endmodule
"""


def _manifest(tmp: Path, rtl: str, top: str) -> dict:
    (tmp / "src").mkdir(parents=True, exist_ok=True)
    (tmp / "src" / f"{top}.sv").write_text(rtl)
    (tmp / "src" / "filelist.f").write_text(f"{top}.sv\n")
    return {"top": top, "rtl": {"filelist": "src/filelist.f"}, "_root": str(tmp),
            "_path": str(tmp / "formal" / "design.json"), "parameters": {}}


class _CdcExpectations:
    """CDC expectations shared by both RTL frontends (mixed into a TestCase)."""

    @classmethod
    def _netlist(cls, m: dict) -> dict:
        return netlist(m)

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        m = _manifest(Path(cls.tmp.name), CDC_RTL, "cdc_mix")
        cls.doc = analyze_module(cls._netlist(m))
        cls.by_dest = {x["destination"]: x for x in cls.doc["crossings"]}

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_clocks_and_resets(self) -> None:
        clocks = {c["signal"]: c for c in self.doc["clocks"]}
        self.assertEqual(set(clocks), {"clk_a", "clk_b", "clk_c"})
        resets = {r["signal"]: r for r in self.doc["resets"] if r.get("signal")}
        self.assertEqual(resets["rst_a_n"]["kind"], "async")
        self.assertEqual(resets["rst_a_n"]["active"], "low")
        self.assertEqual(resets["rst_c"]["kind"], "sync")
        self.assertEqual(resets["rst_c"]["active"], "high")
        self.assertEqual(resets["rst_c"]["clock"], "clk_c")

    def test_classes(self) -> None:
        self.assertEqual(self.by_dest["u1"]["class"], "unsynchronized")
        self.assertEqual(self.by_dest["u1"]["severity"], "error")
        self.assertEqual(self.by_dest["s1"]["class"], "two_flop_sync")
        self.assertEqual(self.by_dest["l1"]["class"], "logic_before_sync")
        self.assertEqual(self.by_dest["b1"]["class"], "multi_bit_sync")
        self.assertEqual(self.by_dest["c1"]["class"], "two_flop_sync")  # sync-reset mux is not a hazard
        rdc = [x for x in self.doc["crossings"] if x["class"] == "async_reset_crossing"]
        self.assertTrue(rdc and rdc[0]["destination"] == "r1", self.doc["crossings"])

    def test_signal_domains(self) -> None:
        sd = self.doc["signal_domains"]
        self.assertEqual(sd["y_sync"], ["clk_b"])
        self.assertEqual(sd["y_c"], ["clk_c"])
        self.assertIn("clk_a", sd["d_a"])

    def test_suggested_design_lists_every_domain(self) -> None:
        sug = suggested_design(self.doc)
        self.assertEqual({c["signal"] for c in sug["clocks"]}, {"clk_a", "clk_b", "clk_c"})
        self.assertEqual({r["signal"] for r in sug["resets"]}, {"rst_a_n", "rst_b_n", "rst_c"})
        self.assertTrue(all(r["clock"] for r in sug["resets"]))


@unittest.skipUnless(HAS_Q3A, "q3aformal is not installed")
class CdcClassificationTests(_CdcExpectations, unittest.TestCase):
    """Default RTL frontend (Q3AFORMAL)."""


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class YosysCdcClassificationTests(_CdcExpectations, unittest.TestCase):
    """The same expectations with the Yosys frontend."""

    @classmethod
    def _netlist(cls, m: dict) -> dict:
        return yosys_netlist(m)


@unittest.skipUnless(HAS_Q3A, "q3aformal is not installed")
class InitAndBundleTests(unittest.TestCase):
    def test_init_infers_all_domains_and_bundle_carries_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "dc"
            shutil.copytree(SKILL / "examples" / "dual_clock" / "spec", project / "spec")
            shutil.copytree(SKILL / "examples" / "dual_clock" / "src", project / "src")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "fv.py"), "init", "--project", str(project),
                 "--top", "dual_clock", "--spec", str(project / "spec" / "spec.md"),
                 "--rtl", str(project / "src" / "rtl" / "filelist.f")],
                capture_output=True, text=True, cwd=str(SKILL))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertIn("multi-domain design", proc.stdout)
            design = json.loads((project / "formal" / "design.json").read_text())
            self.assertEqual({c["signal"] for c in design["clocks"]}, {"clk_a", "clk_b"})
            self.assertEqual({r["signal"]: r["clock"] for r in design["resets"]},
                             {"rst_a_n": "clk_a", "rst_b_n": "clk_b"})

    def test_prepare_writes_cdc_report_and_signal_domains(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "cdc"
            shutil.copytree(SKILL / "examples" / "cdc_handshake", project,
                            ignore=shutil.ignore_patterns("build", "results", "reports", "state"))
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "fv.py"), "prepare", "--design",
                 str(project / "formal" / "design.json")],
                capture_output=True, text=True, cwd=str(SKILL))
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            bundle = json.loads((project / "formal" / "schemas" / "input_bundle.json").read_text())
            self.assertEqual(bundle["interface"]["signal_domains"]["o_valid"], ["clk_b"])
            classes = sorted(x["class"] for x in bundle["domains"]["crossings"])
            self.assertEqual(classes, ["handshake_data", "two_flop_sync", "two_flop_sync"])
            self.assertEqual(len(bundle["design"]["clocks"]), 2)
            self.assertTrue((project / "formal" / "reports" / "cdc.md").is_file())


class DomainCoverageTests(unittest.TestCase):
    BUNDLE = {
        "design": {},
        "domains": {"clocks": [{"name": "clk_a", "signal": "clk_a", "flops": 3},
                               {"name": "clk_b", "signal": "clk_b", "flops": 2},
                               {"name": "clk_c", "signal": "clk_c", "flops": 1}],
                    "crossings": [{"id": "CDC-001", "class": "two_flop_sync",
                                   "from_domains": ["clk_a"], "to_domain": "clk_b",
                                   "source": ["a1"], "destination": "s1"}]},
        "features": [], "requirements": [],
    }
    CONTRACT = {
        "design": {"clocks": [{"name": "clk_a", "signal": "clk_a", "domain": "a"},
                              {"name": "clk_b", "signal": "clk_b", "domain": "b"},
                              {"name": "clk_c", "signal": "clk_c", "domain": "c"}]},
        "properties": [
            {"id": "PRP-1", "role": "assert", "domain": "a", "kind": "always", "expr": "x"},
            {"id": "PRP-2", "role": "assert", "domain": "b", "kind": "next", "trigger": "t", "expr": "y"},
        ],
    }

    def test_unchecked_domain_and_crossing_are_gaps(self) -> None:
        gaps = contract_gaps(self.BUNDLE, self.CONTRACT)
        codes = {(g["code"], g["message"].split()[2] if g["code"] == "DOMAIN_NOT_CHECKED" else "") for g in gaps}
        self.assertIn(("DOMAIN_NOT_CHECKED", "c"), codes)
        self.assertTrue(any(g["code"] == "CDC_CROSSING_UNCHECKED" for g in gaps))

    def test_cross_domain_property_checks_the_crossing(self) -> None:
        contract = json.loads(json.dumps(self.CONTRACT))
        contract["properties"].append({"id": "PRP-3", "role": "assert", "domain": "a",
                                       "response_domain": "b", "kind": "response",
                                       "trigger": "t", "response": "r",
                                       "min_delay": 1, "max_delay": 4})
        contract["properties"].append({"id": "PRP-4", "role": "assert", "domain": "c",
                                       "kind": "always", "expr": "z"})
        gaps = contract_gaps(self.BUNDLE, contract)
        self.assertFalse([g for g in gaps if g["code"] in ("DOMAIN_NOT_CHECKED", "CDC_CROSSING_UNCHECKED")],
                         gaps)
        dc = domain_coverage(self.BUNDLE, contract)
        rows = {r["domain"]: r for r in dc["domains"]}
        self.assertEqual(rows["a"]["cross_domain"], ["PRP-3"])
        self.assertIn("PRP-3", rows["b"]["assertions"])

    def test_post_run_unexercised_domain_blocks_in_handoff(self) -> None:
        props = [dict(p, status="PROVEN", activation={"status": "UNCHECKED"}) for p in self.CONTRACT["properties"]]
        props[0]["activation"] = {"status": "UNCONDITIONAL"}
        dc = domain_coverage(self.BUNDLE, self.CONTRACT, props)
        rows = {r["domain"]: r["verdict"] for r in dc["domains"]}
        self.assertEqual(rows, {"a": "CHECKED", "b": "NOT_EXERCISED", "c": "NOT_CHECKED"})
        results = {"properties": [], "feature_correctness": {"features": [], "domain_coverage": dc}}
        doc = build_handoff({"_paths": {}}, None, results, None, self.BUNDLE["domains"])
        kinds = {i["kind"] for i in doc["items"]}
        self.assertIn("domain_not_exercised", kinds)
        self.assertIn("domain_not_checked", kinds)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAS_YOSYS and shutil.which("sby"), "yosys and sby are required")
class CdcHandshakeLiveTests(unittest.TestCase):
    """End-to-end multi-domain example on SymbiYosys."""

    def _project(self, tmp: Path) -> Path:
        project = tmp / "cdc_handshake"
        shutil.copytree(SKILL / "examples" / "cdc_handshake", project,
                        ignore=shutil.ignore_patterns("build", "results", "reports", "state"))
        return project

    def _run(self, project: Path) -> dict:
        import os
        env = dict(os.environ, FV_ALLOW_MISSING_SVA_APPROVAL="1")
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS / "fv.py"), "run", "--design",
             str(project / "formal" / "design.json"), "--backend", "symbiyosys",
             "--jobs", "4", "--quiet"],
            capture_output=True, text=True, cwd=str(SKILL), env=env)
        self.assertIn(proc.returncode, (0, 1), proc.stdout + proc.stderr)
        return json.loads((project / "formal" / "results" / "formal_results.json").read_text())

    def test_example_passes_and_every_domain_is_checked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = self._run(self._project(Path(tmp)))
            self.assertEqual(res["summary"]["overall"], "PASS", res["summary"])
            by = {p["id"]: p for p in res["properties"]}
            self.assertIn(by["PRP-REQ-005-01"]["status"], ("PROVEN", "BMC_PASS"))
            self.assertEqual(by["PRP-REQ-005-01"]["activation"]["status"], "WITNESSED")
            doms = {d["domain"]: d["verdict"]
                    for d in res["feature_correctness"]["domain_coverage"]["domains"]}
            self.assertEqual(doms, {"a": "CHECKED", "b": "CHECKED"})

    def test_latency_counted_in_the_wrong_clock_is_refuted(self) -> None:
        """'o_busy is 0 within 4 clk_a edges after o_valid' cannot hold for every
        clock ratio: with clk_a much faster, A completes and starts a new transfer
        before o_valid is seen. The cross-domain check must find that."""
        with tempfile.TemporaryDirectory() as tmp:
            project = self._project(Path(tmp))
            cpath = project / "formal" / "schemas" / "formal_contract.json"
            c = json.loads(cpath.read_text())
            ev = c["requirements"][4]["evidence"]
            c["properties"].append({
                "id": "PRP-REQ-005-02", "req": "REQ-005", "feature": "F03",
                "domain": "b", "response_domain": "a", "kind": "response", "role": "assert",
                "title": "o_busy clears within 4 clk_a edges after o_valid",
                "trigger": "o_valid", "response": "!o_busy",
                "min_delay": 1, "max_delay": 4, "evidence": ev})
            c["requirements"][4]["properties"].append("PRP-REQ-005-02")
            cpath.write_text(json.dumps(c, indent=2))
            res = self._run(project)
            by = {p["id"]: p for p in res["properties"]}
            self.assertEqual(by["PRP-REQ-005-02"]["status"], "FAIL")
            self.assertEqual(by["PRP-REQ-005-01"]["status"] in ("PROVEN", "BMC_PASS"), True)
