"""Multi clock/reset domain support of the deterministic engine.

Unit tests need no tool.  Live tests run SymbiYosys on scratch copies of
examples/dual_clock and on a small inline derived-clock design.

    python3 -m unittest tests.test_multidomain_engine -v
"""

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

import fv_render  # noqa: E402
import fv_sby  # noqa: E402
import fv_yosys  # noqa: E402
from fv_contract import Validation, validate_domains  # noqa: E402

DUAL_CLOCK = SKILL / "examples" / "dual_clock"

DUAL_DESIGN = {
    "name": "dual_clock", "top": "dual_clock",
    "clock": {"signal": "clk_a", "edge": "posedge"},
    "reset": {"signal": "rst_a_n", "active": "low", "kind": "async", "cycles": 2},
    "clocks": [
        {"name": "clk_a", "signal": "clk_a", "edge": "posedge", "domain": "a"},
        {"name": "clk_b", "signal": "clk_b", "edge": "posedge", "domain": "b"},
    ],
    "resets": [
        {"name": "rst_a", "signal": "rst_a_n", "active": "low", "kind": "async", "cycles": 2,
         "domain": "a", "clock": "clk_a"},
        {"name": "rst_b", "signal": "rst_b_n", "active": "low", "kind": "async", "cycles": 3,
         "domain": "b", "clock": "clk_b"},
    ],
    "parameters": {},
}

DUAL_PORTS = (
    [{"name": n, "direction": "input", "dims": [], "width": 1}
     for n in ("clk_a", "rst_a_n", "clk_b", "rst_b_n", "i_req")]
    + [{"name": n, "direction": "output", "dims": [], "width": 1}
       for n in ("o_ack", "dbg_req_a", "dbg_req_b_sync")]
)
DUAL_INTERFACE = {"top": "dual_clock", "ports": DUAL_PORTS, "parameters": {}}

XRESP = {"id": "PRP-X-01", "kind": "response", "role": "assert", "clock": "clk_a",
         "reset": "rst_a", "trigger": "i_req", "response": "o_ack", "response_domain": "b",
         "min_delay": 1, "max_delay": 4, "title": "request acknowledged in domain b"}

DIV_RTL = """module divtop (
  input  logic clk_fast,
  input  logic clk_div2,
  input  logic rst_f_n,
  input  logic rst_d_n,
  output logic c,
  output logic g,
  output logic v
);
  always_ff @(posedge clk_fast or negedge rst_f_n)
    if (!rst_f_n) c <= 1'b0; else c <= ~c;
  // Samples c on the divided clock: with a 2:1 relation the sample phase is
  // fixed, so g never changes once v is set.
  always_ff @(posedge clk_div2 or negedge rst_d_n)
    if (!rst_d_n) begin g <= 1'b0; v <= 1'b0; end
    else begin g <= c; v <= 1'b1; end
endmodule
"""


def _has(tool: str) -> bool:
    return shutil.which(tool) is not None


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["FV_ALLOW_MISSING_SVA_APPROVAL"] = "1"
    return subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(cwd),
                          capture_output=True, text=True, env=env, timeout=900)


def _contract(**design_over) -> dict:
    design = json.loads(json.dumps(DUAL_DESIGN))
    design.update(design_over)
    return {"design": design, "properties": []}


def _codes(r: Validation) -> set[str]:
    return {e.code for e in r.errors}


# -- unit: rendering -----------------------------------------------------------------------------

class CrossDomainRenderTests(unittest.TestCase):
    def test_native_sva_of_cross_domain_response(self) -> None:
        body = "\n".join(fv_render._sva_body(XRESP, DUAL_DESIGN))
        self.assertIn("(i_req)", body)
        self.assertIn("|=> @(posedge clk_b) ##[0:3] (o_ack)", body)
        exact = dict(XRESP, min_delay=2, max_delay=2)
        self.assertIn("|=> @(posedge clk_b) ##1 (o_ack)",
                      "\n".join(fv_render._sva_body(exact, DUAL_DESIGN)))
        checker = fv_render._sva_checker([XRESP], DUAL_DESIGN, DUAL_INTERFACE)
        self.assertIn("@(posedge clk_a) disable iff ((!rst_a_n) || (!rst_b_n))", checker)

    def test_monitor_uses_attempt_oracle(self) -> None:
        mon = fv_render._xresponse_monitor(XRESP, DUAL_DESIGN, DUAL_INTERFACE, "fv_mon_x")
        self.assertIn("input logic fv_pick", mon)
        self.assertIn("always_ff @(posedge clk_a)", mon)
        self.assertIn("always_ff @(posedge clk_b)", mon)
        self.assertIn("fv_pick && fv_armed", mon)
        self.assertIn("8'd4", mon)
        target = fv_render.response_target(DUAL_DESIGN, XRESP)
        self.assertEqual((target["clock"], target["reset"]), ("clk_b", "rst_b_n"))

    def test_activation_cover_is_the_source_trigger(self) -> None:
        aux, _ = fv_render.activation_covers([XRESP], DUAL_DESIGN)
        self.assertEqual(aux[0]["expr"], "i_req")
        self.assertEqual(aux[0]["clock"], "clk_a")
        self.assertNotIn("response_domain", aux[0])

    def test_sby_wrapper_drives_every_reset_and_derived_clock(self) -> None:
        design = json.loads(json.dumps(DUAL_DESIGN))
        design["clocks"].append({"name": "clk_c", "signal": "clk_c", "edge": "posedge",
                                 "domain": "c", "source": "clk_a", "divide_by": 3})
        ports = DUAL_PORTS + [{"name": "clk_c", "direction": "input", "dims": [], "width": 1}]
        harness = {"design": design, "interface": {"top": "dual_clock", "ports": ports},
                   "formal": {"reset_plan": "free"}, "files": {}}
        prop = {"id": "P", "kind": "next", "role": "assert", "clock": "clk_a", "reset": "rst_a",
                "monitor": "m"}
        for induction in (False, True):
            text = fv_sby._wrapper(harness, prop, "top", induction, False)
            header = text.split(");", 1)[0]
            self.assertNotIn("input logic rst_b_n", header)
            self.assertNotIn("input logic rst_a_n", header)
            self.assertNotIn("input logic clk_c", header)
            self.assertIn("input logic fv_rst_free_rst_b_n", header)
            self.assertIn("fv_rst_q_rst_b_n <= fv_rst_free_rst_b_n", text)
            self.assertIn("always_ff @(posedge clk_b) fv_rst_q_rst_b_n", text)
            if not induction:
                self.assertIn("(fv_rc_rst_b_n + 16'd1) >= 16'd3) fv_rd_rst_b_n <= 1'b1;", text)
                self.assertIn("(fv_rc_rst_a_n + 16'd1) >= 16'd2) fv_rd_rst_a_n <= 1'b1;", text)
                self.assertIn("wire rst_b_n = fv_rd_rst_b_n ? fv_rst_q_rst_b_n : 1'b0;", text)
        self.assertIn("wire clk_c = fv_dr_clk_c && (fv_dv_clk_c < 8'd1);", text)

    def test_yosys_drives_all_resets_of_a_single_clock_design(self) -> None:
        design = {
            "name": "d", "top": "d", "clock": {"signal": "clk", "edge": "posedge"},
            "reset": {"signal": "rst_n", "active": "low", "kind": "async", "cycles": 2},
            "resets": [
                {"name": "rst", "signal": "rst_n", "active": "low", "kind": "async", "cycles": 2,
                 "clock": "clk"},
                {"name": "srst", "signal": "srst", "active": "high", "kind": "sync", "cycles": 3,
                 "clock": "clk"},
            ],
        }
        harness = {"design": design, "formal": {"reset_plan": "free"}}
        args = " ".join(fv_yosys._reset_args(harness, {"id": "P"}, 6))
        self.assertIn("-set-at 1 rst_n 0", args)
        self.assertIn("-set-at 3 srst 1", args)
        self.assertNotIn("-set-at 4 srst", args)
        self.assertFalse(fv_render.is_multiclock(design))


class ResetSequencingRenderTests(unittest.TestCase):
    def _design(self) -> dict:
        design = json.loads(json.dumps(DUAL_DESIGN))
        design["resets"][0]["release_after"] = ["rst_b"]
        return design

    def test_sby_release_waits_for_prerequisite(self) -> None:
        design = self._design()
        entries = {e["signal"]: e for e in fv_render.reset_entries(design)}
        self.assertEqual(entries["rst_a_n"]["release_after"], ["rst_b_n"])
        harness = {"design": design, "interface": DUAL_INTERFACE,
                   "formal": {"reset_plan": "initial_only"}, "files": {}}
        prop = {"id": "P", "kind": "next", "role": "assert", "clock": "clk_a", "reset": "rst_a",
                "monitor": "m"}
        text = fv_sby._wrapper(harness, prop, "top", False, False)
        self.assertIn("(fv_rc_rst_a_n + 16'd1) >= 16'd2 && fv_rd_rst_b_n) fv_rd_rst_a_n <= 1'b1;",
                      text)
        # Every phase register is declared before any release condition reads it.
        self.assertLess(text.index("logic fv_rd_rst_b_n;"),
                        text.index("&& fv_rd_rst_b_n)"))

    def test_single_clock_release_steps(self) -> None:
        design = {
            "clock": {"signal": "clk", "edge": "posedge"},
            "reset": {"signal": "rst_n", "active": "low", "cycles": 2},
            "resets": [
                {"name": "rst", "signal": "rst_n", "active": "low", "cycles": 2,
                 "clock": "clk", "release_after": "srst"},
                {"name": "srst", "signal": "srst", "active": "high", "cycles": 3, "clock": "clk"},
            ],
        }
        self.assertEqual(fv_render.reset_release_steps(design), {"rst_n": 4, "srst": 3})
        args = " ".join(fv_yosys._reset_args({"design": design, "formal": {}}, {"id": "P"}, 8))
        self.assertIn("-set-at 4 rst_n 0", args)
        self.assertNotIn("-set-at 5 rst_n", args)


# -- unit: validation ----------------------------------------------------------------------------

class DomainValidationTests(unittest.TestCase):
    def test_property_domain_required_with_two_clocks(self) -> None:
        c = _contract()
        c["properties"] = [{"id": "P1", "kind": "always", "role": "assert", "expr": "o_ack"},
                           {"id": "P2", "kind": "always", "role": "assert", "expr": "o_ack",
                            "domain": "b"}]
        r = Validation()
        validate_domains(c, {}, DUAL_INTERFACE, r)
        self.assertEqual([e.where for e in r.errors if e.code == "PROP_DOMAIN_REQUIRED"],
                         ["property P1"])
        # A bundle that knows of two clocks makes the rule apply too.
        single = {"design": {"name": "d", "top": "d", "clock": {"signal": "clk_a"},
                             "reset": {"signal": "rst_a_n"}},
                  "properties": [{"id": "P1", "kind": "always", "role": "assert", "expr": "x"}]}
        r = Validation()
        validate_domains(single, {"design": {"clocks": [{"signal": "clk_a"}, {"signal": "clk_b"}]}},
                         DUAL_INTERFACE, r)
        self.assertIn("PROP_DOMAIN_REQUIRED", _codes(r))

    def test_reset_clock_rules(self) -> None:
        c = _contract()
        c["design"]["resets"][1]["clock"] = "clk_missing"
        r = Validation()
        validate_domains(c, {}, DUAL_INTERFACE, r)
        self.assertIn("DESIGN_RESET_CLOCK", _codes(r))
        c = _contract()
        c["design"]["resets"][1]["domain"] = "a"
        r = Validation()
        validate_domains(c, {}, DUAL_INTERFACE, r)
        self.assertIn("DESIGN_RESET_CLOCK", _codes(r))
        c = _contract()
        del c["design"]["resets"][1]["clock"]
        r = Validation()
        validate_domains(c, {}, DUAL_INTERFACE, r)
        self.assertIn("DESIGN_RESET_CLOCK", _codes(r))
        r = Validation()
        validate_domains(_contract(), {}, DUAL_INTERFACE, r)
        self.assertEqual(r.errors, [])

    def test_cross_domain_response_rules(self) -> None:
        def errors(prop: dict) -> set[str]:
            c = _contract()
            c["properties"] = [prop]
            r = Validation()
            validate_domains(c, {}, DUAL_INTERFACE, r)
            return _codes(r)

        self.assertEqual(errors(XRESP), set())
        self.assertIn("PROP_RESPONSE_DOMAIN",
                      errors(dict(XRESP, kind="next", expr="o_ack")))
        self.assertIn("PROP_RESPONSE_DOMAIN", errors(dict(XRESP, response_domain="zz")))
        self.assertIn("PROP_RESPONSE_DOMAIN", errors(dict(XRESP, response_domain="a")))
        self.assertIn("PROP_RESPONSE_DOMAIN", errors(dict(XRESP, response_reset="rst_zz")))
        self.assertIn("PROP_RESPONSE_DOMAIN",
                      errors(dict(XRESP, response_clock="clk_a")))

    def test_reset_order_rules(self) -> None:
        def errors(**fields) -> set[str]:
            c = _contract()
            for i, value in fields.items():
                c["design"]["resets"][int(i[1:])]["release_after"] = value
            r = Validation()
            validate_domains(c, {}, DUAL_INTERFACE, r)
            return _codes(r)

        self.assertNotIn("DESIGN_RESET_ORDER", errors(r0=["rst_b"]))
        self.assertNotIn("DESIGN_RESET_ORDER", errors(r0="rst_b_n"))
        self.assertIn("DESIGN_RESET_ORDER", errors(r0=["rst_zz"]))
        self.assertIn("DESIGN_RESET_ORDER", errors(r0=["rst_a"]))
        self.assertIn("DESIGN_RESET_ORDER", errors(r0=["rst_b"], r1=["rst_a"]))
        self.assertIn("DESIGN_RESET_ORDER", errors(r0=[3]))

    def test_derived_clock_rules(self) -> None:
        def errors(entry: dict) -> set[str]:
            c = _contract()
            c["design"]["clocks"].append(entry)
            r = Validation()
            validate_domains(c, {}, DUAL_INTERFACE, r)
            return _codes(r)

        ok = {"name": "clk_c", "signal": "clk_c", "domain": "c", "source": "clk_a", "divide_by": 2}
        self.assertNotIn("DESIGN_DERIVED_CLOCK", errors(ok))
        self.assertIn("DESIGN_DERIVED_CLOCK", errors(dict(ok, source="clk_zz")))
        self.assertIn("DESIGN_DERIVED_CLOCK", errors(dict(ok, divide_by=1)))
        self.assertIn("DESIGN_DERIVED_CLOCK", errors(dict(ok, divide_by="2")))
        c = _contract()
        c["design"]["clocks"] += [ok, {"name": "clk_d", "signal": "clk_d", "source": "clk_c",
                                       "divide_by": 2}]
        r = Validation()
        validate_domains(c, {}, DUAL_INTERFACE, r)
        self.assertIn("DESIGN_DERIVED_CLOCK", _codes(r))

    def test_domains_must_match_design_inference(self) -> None:
        bundle = {"design": {"clocks": [{"name": "clk_a", "signal": "clk_a"}],
                             "resets": [{"signal": "rst_a_n"}, {"signal": "rst_b_n"}]}}
        r = Validation()
        validate_domains(_contract(), bundle, DUAL_INTERFACE, r)
        mism = [e for e in r.errors if e.code == "DESIGN_DOMAINS_MISMATCH"]
        self.assertEqual(len(mism), 1)
        self.assertIn("clk_b", mism[0].message)

    def test_cross_domain_sampling_warning(self) -> None:
        c = _contract()
        c["properties"] = [
            {"id": "P1", "kind": "always", "role": "assert", "clock": "clk_a",
             "expr": "!o_ack || dbg_req_a"},
            {"id": "P2", "kind": "always", "role": "assert", "domain": "b", "expr": "o_ack"},
            dict(XRESP),
        ]
        bundle = {"interface": {"signal_domains": {"o_ack": ["b"], "dbg_req_a": ["a"],
                                                   "i_req": ["a"]}}}
        r = Validation()
        validate_domains(c, bundle, DUAL_INTERFACE, r)
        warned = sorted(w.where for w in r.warnings if w.code == "EXPR_CROSS_DOMAIN")
        # Only P1 samples o_ack (domain b) in domain a; the cross-domain
        # response evaluates `response` in its destination domain.
        self.assertEqual(warned, ["property P1.expr"])


# -- live: SymbiYosys ----------------------------------------------------------------------------

def _copy_dual(tmp: Path) -> Path:
    dst = tmp / "dual_clock"
    shutil.copytree(DUAL_CLOCK, dst)
    shutil.rmtree(dst / "formal" / "build", ignore_errors=True)
    return dst


def _edit_contract(proj: Path, fn) -> None:
    path = proj / "formal" / "schemas" / "formal_contract.json"
    contract = json.loads(path.read_text())
    fn(contract)
    path.write_text(json.dumps(contract, indent=2))


def _base_prop(contract: dict, **fields) -> dict:
    base = next(p for p in contract["properties"] if p["id"] == "PRP-REQ-002-01")
    prop = {k: v for k, v in base.items()
            if k not in ("expr", "trigger", "obligation", "intent", "proof")}
    prop.update(fields)
    return prop


def _run(proj: Path, *args: str) -> dict[str, dict]:
    design = proj / "formal" / "design.json"
    prep = _cli("prepare", "--design", str(design), "--quiet", cwd=proj)
    assert prep.returncode == 0, prep.stdout + prep.stderr
    r = _cli("run", "--design", str(design), "--backend", "symbiyosys", "--no-review",
             "--jobs", "4", *args, cwd=proj)
    results = proj / "formal" / "results" / "formal_results.json"
    assert results.is_file(), r.stdout + r.stderr
    doc = json.loads(results.read_text())
    return {p["id"]: p for p in doc["properties"]}


@unittest.skipUnless(_has("yosys") and _has("sby"), "yosys and sby required")
class LiveDualClockTests(unittest.TestCase):
    def test_contract_property_set_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy_dual(Path(tmp))
            res = _run(proj)
            for pid, p in res.items():
                if p.get("role") == "assert":
                    self.assertIn(p["status"], ("PROVEN", "BMC_PASS"), (pid, p.get("error")))
                elif p.get("role") == "cover":
                    self.assertEqual(p["status"], "COVERED", pid)
            sby = (proj / "formal" / "build" / "sby" / "prp_req_002_01" / "bmc.sby").read_text()
            self.assertIn("multiclock on", sby)

    def test_cross_domain_response_window(self) -> None:
        def add(contract: dict) -> None:
            for pid, mx in (("PRP-REQ-002-03", 4), ("PRP-REQ-002-04", 2)):
                contract["properties"].append(_base_prop(
                    contract, id=pid, kind="response", trigger="i_req", response="o_ack",
                    response_domain="b", min_delay=1, max_delay=mx, depth=24,
                    delay_source="engineering_decision",
                    notes="Cross-domain acknowledge latency bound used for engine testing.",
                    title=f"request in a is acknowledged in b within {mx} b edges"))

        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy_dual(Path(tmp))
            _edit_contract(proj, add)
            res = _run(proj, "--property", "PRP-REQ-002-03", "--property", "PRP-REQ-002-04",
                       "--property", "ACT-REQ-002-03")
            self.assertIn(res["PRP-REQ-002-03"]["status"], ("PROVEN", "BMC_PASS"),
                          res["PRP-REQ-002-03"].get("error"))
            self.assertEqual(res["PRP-REQ-002-04"]["status"], "FAIL")
            self.assertTrue(res["PRP-REQ-002-04"].get("counterexample"))
            self.assertEqual(res["ACT-REQ-002-03"]["status"], "COVERED")
            harness = json.loads((proj / "formal" / "src" / "generated" / "fv_manifest.json")
                                 .read_text())
            entry = next(p for p in harness["properties"] if p["id"] == "PRP-REQ-002-03")
            self.assertEqual(entry["response_domain"], "b")
            self.assertEqual(entry["response_target"]["clock"], "clk_b")
            self.assertEqual(entry["oracle_inputs"], ["fv_pick"])

    def test_other_domain_reset_is_applied_initially(self) -> None:
        # o_ack (domain b) can only be 1 after a captured request (domain a)
        # if domain b starts from reset.  Before per-domain reset driving,
        # rst_b_n was a free input from cycle 0 and this was a spurious cex.
        def add(contract: dict) -> None:
            contract["properties"].append(_base_prop(
                contract, id="PRP-REQ-002-05", kind="always", expr="!o_ack || dbg_req_a",
                depth=20, title="an acknowledge implies a captured request"))
            contract["scope"]["reset_plan"] = "initial_only"

        with tempfile.TemporaryDirectory() as tmp:
            proj = _copy_dual(Path(tmp))
            _edit_contract(proj, add)
            res = _run(proj, "--property", "PRP-REQ-002-05")
            self.assertIn(res["PRP-REQ-002-05"]["status"], ("PROVEN", "BMC_PASS"),
                          res["PRP-REQ-002-05"].get("error"))
            top = (proj / "formal" / "build" / "sby" / "prp_req_002_05" / "bmc_top.sv").read_text()
            self.assertIn("(fv_rc_rst_b_n + 16'd1) >= 16'd3) fv_rd_rst_b_n <= 1'b1;", top)
            self.assertIn("wire rst_b_n = fv_rd_rst_b_n ? 1'b1 : 1'b0;", top)
            self.assertIn("always_ff @(posedge clk_b) begin", top)


CDC = SKILL / "examples" / "cdc_handshake"


@unittest.skipUnless(_has("yosys") and _has("sby") and CDC.is_dir(),
                     "yosys, sby and examples/cdc_handshake required")
class LiveResetSequencingTests(unittest.TestCase):
    def _copy(self, tmp: Path) -> Path:
        dst = tmp / "cdc_handshake"
        shutil.copytree(CDC, dst)
        shutil.rmtree(dst / "formal" / "build" / "sby", ignore_errors=True)
        return dst

    @staticmethod
    def _set_release_after(proj: Path, value) -> None:
        design_path = proj / "formal" / "design.json"
        design = json.loads(design_path.read_text())
        contract_path = proj / "formal" / "schemas" / "formal_contract.json"
        contract = json.loads(contract_path.read_text())
        for resets in (design.get("resets") or [], contract["design"].get("resets") or []):
            for rst in resets:
                if rst.get("name") == "rst_a":
                    if value is None:
                        rst.pop("release_after", None)
                    else:
                        rst["release_after"] = value
        design_path.write_text(json.dumps(design, indent=2))
        contract_path.write_text(json.dumps(contract, indent=2))

    def test_rdc_bug_found_without_sequencing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = self._copy(Path(tmp))
            self._set_release_after(proj, None)
            res = _run(proj, "--property", "PRP-REQ-004-01")
            self.assertEqual(res["PRP-REQ-004-01"]["status"], "FAIL")

    def test_contract_passes_when_a_releases_after_b(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = self._copy(Path(tmp))
            self._set_release_after(proj, ["rst_b"])
            res = _run(proj)
            for pid, p in res.items():
                if p.get("role") == "assert":
                    self.assertIn(p["status"], ("PROVEN", "BMC_PASS"), (pid, p.get("error")))
                elif p.get("role") == "cover":
                    self.assertEqual(p["status"], "COVERED", pid)
            harness = json.loads((proj / "formal" / "src" / "generated" / "fv_manifest.json")
                                 .read_text())
            entries = {e["signal"]: e for e in harness["design"]["reset_entries"]}
            self.assertEqual(entries["rst_a_n"]["release_after"], ["rst_b"])


def _mini_harness(root: Path, derived: bool, prop: dict, cover: bool = False):
    root.mkdir(parents=True, exist_ok=True)
    (root / "divtop.sv").write_text(DIV_RTL)
    div = {"name": "clk_div2", "signal": "clk_div2", "edge": "posedge", "domain": "div"}
    if derived:
        div.update(source="clk_fast", divide_by=2)
    design = {
        "name": "divtop", "top": "divtop",
        "clock": {"signal": "clk_fast", "edge": "posedge"},
        "reset": {"signal": "rst_f_n", "active": "low", "kind": "async", "cycles": 2},
        "clocks": [{"name": "clk_fast", "signal": "clk_fast", "edge": "posedge",
                    "domain": "fast"}, div],
        "resets": [
            {"name": "rst_f", "signal": "rst_f_n", "active": "low", "kind": "async",
             "cycles": 2, "clock": "clk_fast", "domain": "fast"},
            {"name": "rst_d", "signal": "rst_d_n", "active": "low", "kind": "async",
             "cycles": 2, "clock": "clk_div2", "domain": "div"},
        ],
        "parameters": {}, "reset_cycles": 2,
    }
    ports = ([{"name": n, "direction": "input", "dims": [], "width": 1}
              for n in ("clk_fast", "clk_div2", "rst_f_n", "rst_d_n")]
             + [{"name": n, "direction": "output", "dims": [], "width": 1}
                for n in ("c", "g", "v")])
    interface = {"top": "divtop", "ports": ports, "parameters": {}}
    module = "fv_mon_div"
    if cover:
        mon = fv_render._cover_monitor(prop, design, interface, module, "cover")
    else:
        mon = fv_render._assert_monitor(prop, design, interface, module)
    (root / "mon.sv").write_text(mon)
    (root / "top.sv").write_text(fv_render._wrapper(prop, design, interface, "fv_top_div",
                                                    module, False, cover))
    hprop = {**prop, "file_san": "p", "mode": "cover" if cover else "assert",
             "top": "fv_top_div", "monitor": module, "monitor_file": "mon.sv",
             "top_file": "top.sv", "depth": 30, "reset_cycles": 2, "min_depth": 4,
             "induction": False, "cover_signal": "fv_cover" if cover else None}
    harness = {"_root": str(root),
               "_paths": {"build": str(root / "build"), "reports": str(root / "reports")},
               "design": design, "interface": interface,
               "formal": {"reset_plan": "initial_only", "induction": False, "depth": 30},
               "files": {"dut": [str(root / "divtop.sv")], "include_dirs": [], "defines": []}}
    return fv_sby.run_property(harness, hprop, {"name": "symbiyosys", "engine": "smtbmc"},
                               quiet=True)


@unittest.skipUnless(_has("yosys") and _has("sby"), "yosys and sby required")
class LiveDerivedClockTests(unittest.TestCase):
    PROP = {"id": "PRP-DIV-01", "kind": "next", "role": "assert", "domain": "div",
            "trigger": "v", "expr": "g == prev(g)", "title": "divided clock samples a fixed phase"}

    def test_two_to_one_relation_holds_only_when_declared(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            derived = _mini_harness(root / "derived", True, self.PROP)
            self.assertIn(derived["status"], ("PROVEN", "BMC_PASS"), derived.get("error"))
            top = (root / "derived" / "build" / "sby" / "p" / "bmc_top.sv").read_text()
            self.assertNotIn("input logic clk_div2", top.split(");", 1)[0])
            asynchronous = _mini_harness(root / "async", False, self.PROP)
            self.assertEqual(asynchronous["status"], "FAIL")
            # Non-vacuity: the trigger is reached under the derived relation.
            cov = {"id": "COV-DIV-01", "kind": "cover", "role": "cover", "domain": "div",
                   "expr": "v", "title": "divided domain samples"}
            reached = _mini_harness(root / "cover", True, cov, cover=True)
            self.assertEqual(reached["status"], "COVERED")


if __name__ == "__main__":
    unittest.main()
