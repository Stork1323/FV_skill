"""Q3AFORMAL as the RTL frontend: elaboration parsing, frontend selection,
black-box stubs, constant clock selection, memories, the event-schedule
cross-check, and agreement with the Yosys frontend."""

from __future__ import annotations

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

from fv_q3a_frontend import parse_elaboration  # noqa: E402
from fv_tools import executable, frontend_config, frontend_name  # noqa: E402

HAS_Q3A = executable(frontend_config({})) is not None
HAS_YOSYS = shutil.which("yosys") is not None

ELAB = """Q3A_ELABORATED 1
profile Q3A-FOUR-STATE-DEVELOPMENT
top t
parameter W value=4 type=integer width=32 signed=1
localparam L value=2 width=32
port input clk width=1 type=logic signed=0
port output y width=4 type=logic signed=1
signal r width=4 type=logic signed=0
generate if path="if@12" selected=0
generate for path="for@20" selected=1 iterations=3
instance g[0].u_c module=cell
  parameter P value=1 width=32
  port input A width=4
  port output Y width=1
  connection A <- r [ 3 : 0 ] width=4 direction=input
  connection Y <- w width=1 direction=output
"""


def _manifest(tmp: Path, rtl: str, top: str, frontend: str | None = None) -> dict:
    (tmp / "src").mkdir(parents=True, exist_ok=True)
    (tmp / "src" / f"{top}.sv").write_text(rtl)
    (tmp / "src" / "filelist.f").write_text(f"{top}.sv\n")
    m = {"top": top, "rtl": {"filelist": "src/filelist.f"}, "_root": str(tmp),
         "_path": str(tmp / "formal" / "design.json"), "parameters": {}}
    if frontend:
        m["formal"] = {"frontend": frontend}
    return m


class ElaborationParserTests(unittest.TestCase):
    def test_parse(self) -> None:
        doc = parse_elaboration(ELAB)
        self.assertEqual(doc["top"], "t")
        self.assertEqual(doc["parameters"], {"W": 4})
        self.assertEqual(doc["localparams"], {"L": 2})
        self.assertEqual([(p["name"], p["direction"], p["width"], p["signed"]) for p in doc["ports"]],
                         [("clk", "input", 1, False), ("y", "output", 4, True)])
        self.assertEqual(doc["signals"], {"r": 4})
        self.assertEqual(doc["generate"][0], {"kind": "if", "path": "if@12", "selected": False,
                                              "iterations": None})
        self.assertEqual(doc["generate"][1]["iterations"], 3)
        inst = doc["instances"][0]
        self.assertEqual((inst["path"], inst["module"], inst["parameters"]), ("g[0].u_c", "cell", {"P": 1}))
        self.assertEqual(inst["connections"][0], {"port": "A", "expr": "r [ 3 : 0 ]", "width": 4,
                                                  "direction": "input"})


class FrontendSelectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._env = os.environ.pop("FV_FRONTEND", None)

    def tearDown(self) -> None:
        if self._env is not None:
            os.environ["FV_FRONTEND"] = self._env

    def test_default_is_q3aformal(self) -> None:
        self.assertEqual(frontend_name({}), "q3aformal")

    def test_design_json_then_env_override(self) -> None:
        self.assertEqual(frontend_name({"_formal": {"frontend": "yosys"}}), "yosys")
        os.environ["FV_FRONTEND"] = "q3aformal"
        try:
            self.assertEqual(frontend_name({"_formal": {"frontend": "yosys"}}), "q3aformal")
        finally:
            del os.environ["FV_FRONTEND"]

    def test_unknown_frontend_is_rejected(self) -> None:
        from fv_common import FvError
        with self.assertRaises(FvError):
            frontend_name({"_formal": {"frontend": "verific"}})

    def test_missing_q3aformal_is_a_user_decision(self) -> None:
        """No Q3AFORMAL on PATH: init stops with exit 3 and the two options."""
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "dc"
            shutil.copytree(SKILL / "examples" / "dual_clock" / "spec", project / "spec")
            shutil.copytree(SKILL / "examples" / "dual_clock" / "src", project / "src")
            env = {k: v for k, v in os.environ.items() if k not in ("Q3AFORMAL_HOME", "FV_FRONTEND")}
            env["PATH"] = str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin"
            if shutil.which("q3aformal", path=env["PATH"]) or shutil.which("q3aformal-sourcecheck", path=env["PATH"]):
                self.skipTest("q3aformal is on the system PATH")
            proc = subprocess.run(
                [sys.executable, str(SCRIPTS / "fv.py"), "init", "--project", str(project),
                 "--top", "dual_clock", "--spec", str(project / "spec" / "spec.md"),
                 "--rtl", str(project / "src" / "rtl" / "filelist.f")],
                capture_output=True, text=True, cwd=str(SKILL), env=env)
            self.assertEqual(proc.returncode, 3, proc.stdout + proc.stderr)
            out = proc.stdout + proc.stderr
            self.assertIn("RTL frontend 'q3aformal' cannot run", out)
            self.assertIn("Read the RTL with Yosys instead", out)


@unittest.skipUnless(HAS_Q3A, "q3aformal is not installed")
class Q3AFrontendTests(unittest.TestCase):
    def test_blackbox_is_stubbed_and_reported(self) -> None:
        rtl = """
module bb_top(input logic clk, input logic rst_n, input logic [3:0] a, output logic [3:0] y);
  logic [3:0] w;
  vendor_cell u_cell (.CK(clk), .D(a), .Q(w));
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) y <= '0; else y <= w;
endmodule
"""
        from fv_q3a_frontend import modules, netlist
        from fv_domains import analyze_module
        with tempfile.TemporaryDirectory() as tmp:
            m = _manifest(Path(tmp), rtl, "bb_top")
            mods = {x["module"]: x for x in modules(m)}
            self.assertTrue(mods["vendor_cell"]["blackbox"])
            self.assertEqual(mods["bb_top"]["undefined_submodules"], ["vendor_cell"])
            doc = analyze_module(netlist(m, cross_check=False))
            self.assertEqual(doc["blackboxes"], ["vendor_cell"])
            self.assertEqual([c["signal"] for c in doc["clocks"]], ["clk"])

    def test_constant_clock_select_and_memory(self) -> None:
        rtl = """
module sel_top #(parameter int ASYNC = 0) (
  input logic clk_a, input logic clk_b, input logic rst_n,
  input logic we, input logic [1:0] addr, input logic [7:0] d, output logic [7:0] q);
  logic clk_reg;
  logic [7:0] mem [0:3];
  logic [7:0] unused_q;
  assign clk_reg = (ASYNC == 1) ? clk_b : clk_a;
  always_ff @(posedge clk_reg) if (we) mem[addr] <= d;
  always_ff @(posedge clk_reg or negedge rst_n)
    if (!rst_n) q <= '0; else q <= mem[addr];
  always_ff @(posedge clk_b) unused_q <= d;
endmodule
"""
        from fv_q3a_frontend import netlist
        from fv_domains import analyze_module
        with tempfile.TemporaryDirectory() as tmp:
            m = _manifest(Path(tmp), rtl, "sel_top")
            doc = analyze_module(netlist(m, cross_check=False))
            # The constant ternary selects clk_a; the array is a memory; the dead register is dropped.
            self.assertEqual([(c["signal"], c["flops"]) for c in doc["clocks"]], [("clk_a", 1)])
            self.assertIn("drive no output", " ".join(doc["frontend"].get("notes") or []))
            self.assertEqual(doc["crossings"], [])

    def test_event_schedule_cross_check_agrees(self) -> None:
        from fv_common import load_manifest
        from fv_q3a_frontend import netlist
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "cdc"
            shutil.copytree(SKILL / "examples" / "cdc_handshake", project,
                            ignore=shutil.ignore_patterns("build", "results", "reports", "state"))
            m = load_manifest(project / "formal" / "design.json")
            cc = netlist(m, cross_check=True)["attributes"]["q3a_cross_check"]
            self.assertEqual(cc["status"], "AGREES", cc)
            self.assertEqual(cc["checked"], 12)

    def test_interface_from_elaboration(self) -> None:
        from fv_common import load_manifest
        from fv_design import extract_interface
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "cdc"
            shutil.copytree(SKILL / "examples" / "cdc_handshake", project,
                            ignore=shutil.ignore_patterns("build", "results", "reports", "state"))
            m = load_manifest(project / "formal" / "design.json")
            iface = extract_interface(m)
            self.assertEqual(iface["frontend"], "q3aformal")
            ports = {p["name"]: (p["direction"], p["width"]) for p in iface["ports"]}
            self.assertEqual(ports["o_data"], ("output", 4))
            self.assertEqual(ports["clk_b"], ("input", 1))


@unittest.skipUnless(HAS_Q3A and HAS_YOSYS, "q3aformal and yosys are both required")
class FrontendAgreementTests(unittest.TestCase):
    """Both frontends must find the same clocks, resets and crossing classes."""

    def test_examples_agree(self) -> None:
        from fv_common import load_manifest
        from fv_domains import analyze_module, yosys_netlist
        from fv_q3a_frontend import netlist
        for ex in ("dual_clock", "cdc_handshake", "counter"):
            with self.subTest(example=ex), tempfile.TemporaryDirectory() as tmp:
                project = Path(tmp) / ex
                shutil.copytree(SKILL / "examples" / ex, project,
                                ignore=shutil.ignore_patterns("build", "results", "reports", "state"))
                m = load_manifest(project / "formal" / "design.json")
                q = analyze_module(netlist(m, cross_check=False))
                y = analyze_module(yosys_netlist(m))
                key = lambda d: ([(c["signal"], c["flops"]) for c in d["clocks"]],  # noqa: E731
                                 sorted((r["signal"], r["kind"], r["active"], r["clock"]) for r in d["resets"]),
                                 sorted((x["destination"], x["class"]) for x in d["crossings"]),
                                 d["signal_domains"])
                self.assertEqual(key(q), key(y))


if __name__ == "__main__":
    unittest.main()
