"""Spec-model (auxiliary register) support of the contract and renderer.

Unit tests need no tool.  Live tests build small projects in a temp dir from
the counter fixture (same spec/requirements, replaced RTL and contract) and run
them on Yosys and SymbiYosys:

* a timer counter whose period is reloaded from a shadow register at a
  committed update; the model ``m_period`` lets ``q <= m_period`` pass and a
  mutant that overshoots by one FAILs;
* a 4-entry FIFO checked against a reference model (occupancy, pointers and
  entries); the ordering property FAILs on a mutant that duplicates an entry.

    python3 -m unittest tests.test_models -v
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
from fv_contract import Validation, _validate_models, validate_domains  # noqa: E402

COUNTER = SKILL / "examples" / "counter"

IFACE = {
    "top": "t", "parameters": {"WIDTH": 4}, "localparams": {},
    "ports": [
        {"name": "i_clk", "direction": "input", "dims": [], "width": 1},
        {"name": "i_rst_n", "direction": "input", "dims": [], "width": 1},
        {"name": "i_wr", "direction": "input", "dims": [], "width": 1},
        {"name": "i_period", "direction": "input", "dims": ["[3:0]"], "width": 4},
        {"name": "q", "direction": "output", "dims": ["[3:0]"], "width": 4},
    ],
}
DESIGN = {
    "name": "t", "top": "t", "clock": {"signal": "i_clk", "edge": "posedge"},
    "reset": {"signal": "i_rst_n", "active": "low", "kind": "async", "cycles": 2},
    "parameters": {"WIDTH": 4},
}

TIMER = """module counter #(
  parameter int WIDTH = 4
) (
  input  logic             i_clk,
  input  logic             i_rst_n,
  input  logic             i_wr,
  input  logic [WIDTH-1:0] i_period,
  input  logic             i_commit,
  output logic [WIDTH-1:0] q,
  output logic             o_update
);
  logic [WIDTH-1:0] shadow;
  logic [WIDTH-1:0] period;
  assign o_update = (q == period);
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) begin
      shadow <= '0;
      period <= '0;
      q      <= '0;
    end else begin
      if (i_wr) shadow <= i_period;
      if (q == RELOAD_AT) begin
        q <= '0;
        if (i_commit) period <= shadow;
      end else begin
        q <= q + 1'b1;
      end
    end
  end
endmodule
"""

FIFO = """module counter #(
  parameter int WIDTH = 4
) (
  input  logic             i_clk,
  input  logic             i_rst_n,
  input  logic             i_push,
  input  logic             i_pop,
  input  logic [WIDTH-1:0] i_data,
  output logic [WIDTH-1:0] o_data,
  output logic             o_empty,
  output logic             o_full
);
  logic [WIDTH-1:0] mem [0:3];
  logic [1:0] wp, rp;
  logic [2:0] cnt;
  wire push_ok = i_push && (cnt != 3'd4);
  wire pop_ok  = i_pop && (cnt != 3'd0);
  always_ff @(posedge i_clk) begin
    if (push_ok) mem[wp] <= i_data;
  end
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) begin
      wp <= 2'd0; rp <= 2'd0; cnt <= 3'd0;
    end else begin
      if (push_ok) wp <= wp + 2'd1;
      if (POP_ADVANCE) rp <= rp + 2'd1;
      cnt <= cnt + {2'd0, push_ok} - {2'd0, pop_ok};
    end
  end
  assign o_data  = mem[rp];
  assign o_empty = (cnt == 3'd0);
  assign o_full  = (cnt == 3'd4);
endmodule
"""


def _has(tool: str) -> bool:
    return shutil.which(tool) is not None


def _cli(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["FV_ALLOW_MISSING_SVA_APPROVAL"] = "1"
    return subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(cwd),
                          capture_output=True, text=True, env=env, timeout=900)


def _build(dst: Path, which: str, mutant: bool) -> Path:
    shutil.copytree(COUNTER, dst)
    shutil.rmtree(dst / "formal" / "build", ignore_errors=True)
    if which == "timer":
        rtl = TIMER.replace("RELOAD_AT", "period + 1'b1" if mutant else "period")
    else:
        rtl = FIFO.replace("POP_ADVANCE", "pop_ok && (cnt != 3'd2)" if mutant else "pop_ok")
    (dst / "src" / "rtl" / "counter.sv").write_text(rtl)
    cpath = dst / "formal" / "schemas" / "formal_contract.json"
    contract = json.loads(cpath.read_text())
    old = {p["id"]: p for p in contract["properties"]}

    def prop(pid: str, **fields) -> dict:
        base = {k: old[pid][k] for k in ("id", "req", "feature", "evidence", "severity", "tags")
                if k in old[pid]}
        base.update(fields)
        return base

    if which == "timer":
        contract["models"] = [
            {"name": "m_shadow", "width": "WIDTH", "reset_value": "0",
             "next": "i_wr ? i_period : m_shadow",
             "description": "shadow period register written by i_wr"},
            {"name": "m_period", "width": "WIDTH", "reset_value": "0",
             "next": "(i_commit && o_update) ? m_shadow : m_period",
             "description": "active period, reloaded from the shadow at a committed update"},
        ]
        contract["properties"] = [
            prop("PRP-REQ-001-01", title="Reset clears the timer count", kind="reset_value",
                 role="assert", expr="q == 4'd0", disable_reset=False),
            prop("PRP-REQ-003-01", title="The count never exceeds the active period",
                 kind="always", role="assert", expr="q <= m_period"),
            prop("PRP-REQ-004-01", title="Update is flagged exactly at the period boundary",
                 kind="always", role="assert", expr="o_update == (q == m_period)"),
            prop("PRP-REQ-005-01", title="A committed update loads the shadow period",
                 kind="next", role="assert", trigger="o_update && i_commit && !i_wr",
                 expr="m_period == prev(m_shadow)"),
            prop("COV-REQ-006-01", title="A committed period change is reachable",
                 kind="cover", role="cover",
                 expr="o_update && i_commit && m_shadow != m_period"),
        ]
    else:
        head = ("(m_rp == 2'd0) ? m_e0 : ((m_rp == 2'd1) ? m_e1 : "
                "((m_rp == 2'd2) ? m_e2 : m_e3))")
        push = "(i_push && m_cnt != 3'd4)"
        pop = "(i_pop && m_cnt != 3'd0)"
        contract["models"] = [
            {"name": "m_cnt", "width": 3,
             "next": f"m_cnt + ({push} ? 3'd1 : 3'd0) - ({pop} ? 3'd1 : 3'd0)",
             "description": "reference occupancy of the 4-entry FIFO"},
            {"name": "m_wp", "width": 2, "next": f"{push} ? m_wp + 2'd1 : m_wp",
             "description": "reference write pointer"},
            {"name": "m_rp", "width": 2, "next": f"{pop} ? m_rp + 2'd1 : m_rp",
             "description": "reference read pointer"},
        ] + [
            {"name": f"m_e{i}", "width": "WIDTH",
             "next": f"({push} && m_wp == 2'd{i}) ? i_data : m_e{i}",
             "description": f"reference FIFO entry {i}"}
            for i in range(4)
        ]
        contract["properties"] = [
            prop("PRP-REQ-001-01", title="Reset empties the FIFO", kind="reset_value",
                 role="assert", expr="o_empty == 1'b1", disable_reset=False),
            prop("PRP-REQ-003-01", title="Head of the FIFO is the oldest accepted entry",
                 kind="always", role="assert", expr=f"o_empty || o_data == ({head})"),
            prop("PRP-REQ-004-01", title="Empty flag matches the reference occupancy",
                 kind="always", role="assert", expr="o_empty == (m_cnt == 3'd0)"),
            prop("PRP-REQ-005-01", title="Full flag matches the reference occupancy",
                 kind="always", role="assert", expr="o_full == (m_cnt == 3'd4)"),
            prop("COV-REQ-006-01", title="The FIFO can become full",
                 kind="cover", role="cover", expr="o_full"),
        ]
    cpath.write_text(json.dumps(contract, indent=2))
    return dst


def _run(proj: Path, backend: str) -> dict[str, dict]:
    design = proj / "formal" / "design.json"
    prep = _cli("prepare", "--design", str(design), "--quiet", cwd=proj)
    assert prep.returncode == 0, prep.stdout + prep.stderr
    val = _cli("validate", "--design", str(design), cwd=proj)
    assert val.returncode == 0, val.stdout + val.stderr
    _cli("run", "--design", str(design), "--backend", backend, "--no-review", "--jobs", "4",
         cwd=proj)
    doc = json.loads((proj / "formal" / "results" / "formal_results.json").read_text())
    return {p["id"]: p for p in doc["properties"]}


# -- unit ----------------------------------------------------------------------------------------

def _model_errors(models: list, iface: dict | None = None) -> set[str]:
    r = Validation()
    _validate_models({"models": models}, iface or IFACE, r)
    return {e.code for e in r.errors}


GOOD = {"name": "m_period", "width": "WIDTH", "next": "i_wr ? i_period : m_period",
        "description": "tracks the active period"}


class ModelValidationTests(unittest.TestCase):
    def test_good_model(self) -> None:
        self.assertEqual(_model_errors([GOOD]), set())
        self.assertEqual(_model_errors([dict(GOOD, next="rose(i_wr) ? i_period : prev(m_period)")]),
                         set())

    def test_name_width_and_expression_rules(self) -> None:
        self.assertIn("MODEL_NAME", _model_errors([dict(GOOD, name="period")]))
        self.assertIn("MODEL_NAME", _model_errors([dict(GOOD, name="m_Bad")]))
        self.assertIn("MODEL_NAME", _model_errors([GOOD, GOOD]))
        iface = json.loads(json.dumps(IFACE))
        iface["ports"].append({"name": "m_x", "direction": "input", "dims": [], "width": 1})
        self.assertIn("MODEL_NAME", _model_errors([dict(GOOD, name="m_x")], iface))
        self.assertIn("MODEL_WIDTH", _model_errors([dict(GOOD, width="NOPE")]))
        self.assertIn("MODEL_WIDTH", _model_errors([dict(GOOD, width=0)]))
        self.assertIn("MODEL_NEXT", _model_errors([dict(GOOD, next="")]))
        self.assertIn("MODEL_SIGNAL", _model_errors([dict(GOOD, next="u_dut_internal")]))
        self.assertIn("MODEL_RESET_VALUE", _model_errors([dict(GOOD, reset_value="i_wr")]))
        self.assertIn("SCHEMA_KEY", _model_errors([dict(GOOD, bogus=1)]))
        self.assertIn("EXPR_WIDTH", _model_errors([dict(GOOD, next="rose(m_period)")]))

    def test_models_need_a_domain_and_must_not_cross_domains(self) -> None:
        design = dict(DESIGN, clocks=[
            {"name": "clk_a", "signal": "i_clk", "domain": "a"},
            {"name": "clk_b", "signal": "i_wr", "domain": "b"}])
        contract = {"design": design, "properties": [], "models": [
            {"name": "m_a", "width": 1, "domain": "a", "next": "m_b",
             "description": "reads another domain"},
            {"name": "m_b", "width": 1, "domain": "b", "next": "m_b",
             "description": "domain b model"},
            {"name": "m_c", "width": 1, "next": "m_c", "description": "no domain given"},
        ]}
        r = Validation()
        validate_domains(contract, {}, IFACE, r)
        codes = [(e.code, e.where) for e in r.errors]
        self.assertIn(("MODEL_DOMAIN", "model m_a.next"), codes)
        self.assertIn(("MODEL_DOMAIN_REQUIRED", "model m_c"), codes)
        self.assertFalse(any(w == "model m_b.next" for _c, w in codes))


class ModelRenderTests(unittest.TestCase):
    def _iface(self, models: list) -> dict:
        defs = fv_render.resolve_models({"models": models}, DESIGN, IFACE)
        return {**IFACE, "models": fv_render._model_pseudo_ports(defs), "model_defs": defs}

    def test_monitor_and_checker_share_model_logic(self) -> None:
        models = [dict(GOOD, reset_value="WIDTH - 1"),
                  {"name": "m_seen", "width": 1, "next": "m_seen || rose(i_wr)",
                   "description": "a write has happened"}]
        iface = self._iface(models)
        self.assertEqual(iface["model_defs"][0]["width"], 4)
        prop = {"id": "P", "kind": "next", "role": "assert", "trigger": "m_seen",
                "expr": "q <= prev(m_period)"}
        mon = fv_render._assert_monitor(prop, DESIGN, iface, "fv_mon_p")
        self.assertIn("// spec model: tracks the active period", mon)
        self.assertIn("logic [3:0] m_period;", mon)
        self.assertIn("always_ff @(posedge i_clk or negedge i_rst_n) begin", mon)
        self.assertIn("if (!i_rst_n) m_period <= 4 - 1;", mon)
        self.assertIn("fv_mh_m_seen_i_wr", mon)
        self.assertIn("fv_prev_m_period <= m_period", mon)
        self.assertLess(mon.index("logic [3:0] m_period;"), mon.index("fv_prev_m_period <="))
        # A property that uses only m_seen does not pull in m_period.
        only = fv_render._assert_monitor(dict(prop, expr="q != 4'd15"), DESIGN, iface, "m")
        self.assertNotIn("m_period", only)
        checker = fv_render._sva_checker([prop], DESIGN, iface)
        self.assertIn("// spec model: a write has happened", checker)
        self.assertIn("$past(m_period)", checker)
        self.assertEqual(fv_render.models_used(["m_seen"], iface["model_defs"]), ["m_seen"])
        self.assertEqual(fv_render.models_used(["x"], iface["model_defs"]), [])

    def test_generated_monitor_elaborates(self) -> None:
        if not _has("yosys"):
            self.skipTest("yosys required")
        models = [GOOD, {"name": "m_seen", "width": 1, "next": "m_seen || rose(i_wr)",
                         "description": "a write has happened"}]
        iface = self._iface(models)
        prop = {"id": "P", "kind": "next", "role": "assert", "trigger": "m_seen && stable(m_period)",
                "expr": "q <= prev(m_period)"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "mon.sv"
            path.write_text(fv_render._assert_monitor(prop, DESIGN, iface, "fv_mon_p"))
            r = subprocess.run(["yosys", "-q", "-p",
                                f"read_verilog -formal -sv {path}; prep -top fv_mon_p"],
                               capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


# -- live ----------------------------------------------------------------------------------------

@unittest.skipUnless(_has("yosys"), "yosys required")
class LiveModelTests(unittest.TestCase):
    BACKENDS = ["yosys"] + (["symbiyosys"] if _has("sby") else [])

    def test_timer_period_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = _build(Path(tmp) / "good", "timer", False)
            bad = _build(Path(tmp) / "bad", "timer", True)
            for backend in self.BACKENDS:
                with self.subTest(backend=backend):
                    res = _run(good, backend)
                    for pid in ("PRP-REQ-003-01", "PRP-REQ-004-01", "PRP-REQ-005-01"):
                        self.assertIn(res[pid]["status"], ("PROVEN", "BMC_PASS"),
                                      (pid, res[pid].get("error")))
                    self.assertEqual(res["COV-REQ-006-01"]["status"], "COVERED")
                    self.assertEqual(_run(bad, backend)["PRP-REQ-003-01"]["status"], "FAIL")
            harness = json.loads((good / "formal" / "src" / "generated" / "fv_manifest.json")
                                 .read_text())
            models = {m["name"]: m for m in harness["design"]["models"]}
            self.assertEqual(models["m_period"]["width"], 4)
            self.assertEqual(models["m_period"]["clock"], "i_clk")
            props = {p["id"]: p for p in harness["properties"]}
            self.assertEqual(props["PRP-REQ-003-01"]["models_used"], ["m_shadow", "m_period"])
            self.assertEqual(props["PRP-REQ-001-01"]["models_used"], [])
            self.assertIn("ACT-REQ-005-01", props)
            self.assertEqual(props["ACT-REQ-005-01"]["models_used"], [])
            sva = (good / "formal" / "src" / "generated" / "fv_sva_checker.sv").read_text()
            self.assertIn("// spec model: active period", sva)

    def test_fifo_ordering_against_reference_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = _build(Path(tmp) / "good", "fifo", False)
            bad = _build(Path(tmp) / "bad", "fifo", True)
            for backend in self.BACKENDS:
                with self.subTest(backend=backend):
                    res = _run(good, backend)
                    for pid in ("PRP-REQ-003-01", "PRP-REQ-004-01", "PRP-REQ-005-01"):
                        self.assertIn(res[pid]["status"], ("PROVEN", "BMC_PASS"),
                                      (pid, res[pid].get("error")))
                    self.assertEqual(res["COV-REQ-006-01"]["status"], "COVERED")
                    mut = _run(bad, backend)
                    # The duplicating mutant keeps the flags right but breaks ordering.
                    self.assertEqual(mut["PRP-REQ-003-01"]["status"], "FAIL")
                    self.assertIn(mut["PRP-REQ-004-01"]["status"], ("PROVEN", "BMC_PASS"))


if __name__ == "__main__":
    unittest.main()
