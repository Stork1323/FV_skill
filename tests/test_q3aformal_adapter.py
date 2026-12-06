"""Q3AFORMAL adapter tests.

The mocked tests replace the q3aformal executable with a small Python script
that validates the command line the way the real tool does (fresh output
directories, per-engine flags, limits) and answers with canned JSON chosen per
check label.  The live tests run only when q3aformal is on PATH.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))

import fv_q3aformal as q3a  # noqa: E402
from fv_common import FvError  # noqa: E402

FAKE = r'''
import json, os, sys
from pathlib import Path

argv = sys.argv[1:]
scen = json.loads(Path(os.environ["FAKE_Q3A_SCENARIO"]).read_text())
with open(os.environ["FAKE_Q3A_LOG"], "a") as fh:
    fh.write(json.dumps(argv) + "\n")

def out(obj, code, stderr=""):
    if stderr:
        sys.stderr.write(stderr + "\n")
    sys.stdout.write(obj if isinstance(obj, str) else json.dumps(obj))
    sys.stdout.write("\n")
    sys.exit(code)

def setup_error(msg):
    out({"schema_version": 1, "exit_code": 2, "status": "SETUP_ERROR"}, 2, "Q3A_PROVE_ERROR " + msg)

if argv[:1] == ["--version"]:
    v = scen.get("version", {"schema_version": 1, "tool": "q3aformal-sourcecheck", "build_id": "fake",
                             "build_configuration": "Q3A_ENABLE_DEVELOPMENT_EVENT_MASK;Q3A_ENABLE_DEVELOPMENT_SAMPLED_VALUES",
                             "checker_id": "fake-checker"})
    out(v, 0)

if argv[:2] == ["trace", "window"]:
    window = {"schema": "Q3A-TRACE-WINDOW-1", "property": "x", "candidate_frame": 3, "frame_count": 4,
              "signals": [
                  {"id": 0, "name": "i_clk", "width": 1, "changes": [[0, "0x1"]]},
                  {"id": 1, "name": "i_rst_n", "width": 1, "changes": [[0, scen.get("rst0", "0x0")], [2, "0x1"]]},
                  {"id": 2, "name": "i_inc", "width": 1, "changes": [[0, "0x1"]]},
                  {"id": 3, "name": "q", "width": 4, "changes": [[0, "0xf"], [1, "0x0"], [3, "0x1"]]},
                  {"id": 4, "name": "__q3a_history_valid_stage_0", "width": 1, "changes": [[0, "0x0"]]},
              ]}
    first, last = int(argv[argv.index("--first") + 1]), int(argv[argv.index("--last") + 1])
    if last >= 4 or first > last:
        out("", 1, "Q3A_TRACE_INPUT_ERROR indexed trace: window exceeds the trace frame range")
    out(window, 0)

cmd = argv[0]
opts = {}
i = 2
while i < len(argv):
    if argv[i] in ("--trace-all", "--check-activation"):
        opts[argv[i]] = True
        i += 1
    else:
        opts[argv[i]] = argv[i + 1] if i + 1 < len(argv) else None
        i += 2
prop = opts.get("--property") or ""
label = prop.split(".", 1)[-1]

if cmd in ("verify-pdr", "dev-verify-event-proof"):
    v = scen.get("verify", "ok")
    if cmd == "verify-pdr":
        if v == "ok":
            out("Q3A_PDR_RUN_CONFIGURATION VERIFIED sha256=abc\nQ3A_PDR_CERTIFICATE VERIFIED", 0)
        out("Q3A_PDR_CERTIFICATE REJECTED", 3)
    if v == "ok":
        out({"schema_version": 1, "status": "PROOF_REVALIDATED", "exit_code": 0}, 0)
    out({"schema_version": 1, "status": "REJECTED", "exit_code": 3}, 3)

if not prop.startswith("fv_q3a_chk."):
    setup_error("property must be selected through the checker instance")
manifest = Path(argv[1])
if not manifest.is_file():
    setup_error("missing manifest")
text = manifest.read_text()
for line in text.splitlines():
    if line.startswith("source "):
        rel = line.split('"')[1]
        if ".." in rel or rel.startswith("/") or not (manifest.parent / rel).is_file():
            setup_error("bad source path " + rel)

timeout = opts.get("--timeout-ms")
if timeout is None or not (1 <= int(timeout) <= 86400000):
    setup_error("missing or out-of-range --timeout-ms")

kind = None
out_dir = None
if cmd == "prove":
    engine = opts.get("--engine")
    if engine == "pdr":
        if "--evidence-dir" not in opts or "--max-depth" not in opts or "--frames" in opts:
            setup_error("usage: pdr --evidence-dir DIR [--max-depth N]")
        if not (1 <= int(opts["--max-depth"]) <= 128):
            setup_error("--max-depth out of range")
        kind, out_dir = "proof", Path(opts["--evidence-dir"])
    elif engine == "bmc":
        if "--frames" not in opts or "--evidence-dir" in opts:
            setup_error("usage: --bmc <project.q3a> --property <name> --frames <n>")
        kind = "bounded"
    elif engine == "induction":
        if "--k" not in opts or "--output-prefix" not in opts or "--evidence-dir" in opts:
            setup_error("usage: --prove-inductive ... --output-prefix <path-prefix>")
        kind = "induction"
    else:
        setup_error("unknown engine")
    bundle = opts.get("--bundle-dir")
    if bundle and Path(bundle).exists():
        out({"schema_version": 1, "exit_code": 3, "status": "ENGINE_ERROR"}, 3, "Q3A_BUNDLE_ERROR exists")
elif cmd == "dev-prove-events":
    if "--output-dir" not in opts or "--max-depth" not in opts:
        out({"schema_version": 1, "status": "REJECTED", "exit_code": 2}, 2, "Q3A_EVENT_ERROR usage")
    kind, out_dir = "proof", Path(opts["--output-dir"])
elif cmd == "dev-check-events":
    if "--output-dir" not in opts or "--frames" not in opts:
        out({"schema_version": 1, "status": "REJECTED", "exit_code": 2}, 2, "Q3A_EVENT_ERROR usage")
    kind, out_dir = "bounded", Path(opts["--output-dir"])
else:
    setup_error("unknown command " + cmd)

if out_dir is not None:
    if out_dir.exists():
        out({"schema_version": 1, "exit_code": 3, "status": "ENGINE_ERROR"}, 3,
            "Q3A_PDR_ERROR PDR evidence directory already exists")
    if not out_dir.parent.is_dir():
        setup_error("output parent missing")

resp = (scen["responses"].get(f"{label}@{kind}@{opts.get('--frames')}") if opts.get("--frames") else None) \
    or scen["responses"].get(label + "@" + kind) or scen["responses"].get(label) or scen.get("default")
if resp is None:
    setup_error("no canned response for " + label)
if "raw" in resp:
    out(resp["raw"], resp.get("exit", 0), resp.get("stderr", ""))
status = resp["status"]
code = resp.get("exit", {"PROVEN": 0, "FAIL": 0, "BOUNDED_FAIL": 0, "COVERED": 0, "UNREACHABLE": 0,
                         "SETUP_ERROR": 2, "UNSUPPORTED": 2, "REJECTED": 2, "ENGINE_ERROR": 3}.get(status, 1))
obj = {"schema_version": 1, "exit_code": resp.get("json_exit", code), "status": status}
obj.update(resp.get("extra", {}))
if cmd == "prove":
    obj["run_configuration"] = {"engine": opts.get("--engine"), "semantic_profile": "fake", "property": prop}
    obj["properties"] = [{"name": prop, "status": status}]
    if status in ("PROVEN", "UNREACHABLE"):
        obj["certificate"] = {"model_sha256": "feedface", "checker_id": "fake-checker"}
else:
    obj["profile"] = "Q3A-FREE-EVENT-MASK-SYNTHESIS-DEVELOPMENT"
    obj["property"] = prop
    if status in ("PROVEN", "UNREACHABLE"):
        obj["certificate_model_sha256"] = "beefcafe"
if out_dir is not None and status not in ("SETUP_ERROR", "UNSUPPORTED", "REJECTED"):
    out_dir.mkdir()
    (out_dir / "run-configuration.json").write_text(json.dumps({"fake": True, "property": prop}))
if resp.get("trace"):
    if cmd == "prove":
        tdir = Path(opts["--bundle-dir"]) / "properties" / prop
        tdir.mkdir(parents=True)
        (tdir / "trace.q3atrace").write_text("Q3ATRC1")
    else:
        (out_dir / "witness.q3t").write_text("Q3ATRC1")
out(obj, code, resp.get("stderr", ""))
'''

DUT_SYNC = """module counter #(parameter int WIDTH = 4) (
  input logic i_clk, input logic i_rst_n, input logic i_inc, output logic [WIDTH-1:0] q);
  always_ff @(posedge i_clk) begin
    if (!i_rst_n) q <= '0;
    else if (i_inc) q <= q + 1'b1;
  end
endmodule
"""

DUT_ASYNC = DUT_SYNC.replace("@(posedge i_clk)", "@(posedge i_clk or negedge i_rst_n)")

CHECKER = """// Generated test checker
module fv_sva_checker (
  input logic i_clk,
  input logic i_rst_n,
  input logic i_inc,
  input logic [3:0] q
);
  // ASM-001 [REQ-0] environment
  fv_asm_001: assume property (
    @(posedge i_clk)
    i_inc |-> 1'b1
  );
  // PRP-001 [REQ-1] hold
  fv_prp_001: assert property (
    @(posedge i_clk)
    ((i_rst_n && !i_inc)) |=> (q == $past(q))
  ) else $error("formal-sva: PRP-001 failed");
  // PRP-002 [REQ-2] bad
  fv_prp_002: assert property (
    @(posedge i_clk)
    q != 4'd5
  ) else $error("formal-sva: PRP-002 failed");
  // COV-001 [REQ-3] reach
  fv_cov_001: cover property (
    @(posedge i_clk)
    (i_inc && q == 4'd3)
  );
  // PRP-DIS [REQ-4] uses disable iff
  fv_prp_dis: assert property (
    @(posedge i_clk) disable iff (!i_rst_n)
    i_inc |=> (q != 4'd0)
  ) else $error("formal-sva: PRP-DIS failed");
  // PRP-ROSE [REQ-5] sampled value
  fv_prp_rose: assert property (
    @(posedge i_clk)
    $rose(i_inc) |-> 1'b1
  );
  // PRP-JUNK [REQ-6] something Q3A cannot parse, must not leak into others
  fv_prp_junk: assert property (
    @(posedge i_clk)
    i_inc |-> ##[1:$] q inside {1, 2}
  );
endmodule

bind counter fv_sva_checker fv_bind (.*);
"""

PORTS = [
    {"name": "i_clk", "direction": "input", "width": 1, "dims": []},
    {"name": "i_rst_n", "direction": "input", "width": 1, "dims": []},
    {"name": "i_inc", "direction": "input", "width": 1, "dims": []},
    {"name": "q", "direction": "output", "width": 4, "dims": ["[3:0]"]},
]


class _FakeQ3ABase(unittest.TestCase):
    """Fake q3aformal executable plumbing (no tests of its own)."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="q3a_mock_"))
        self.fake = self.tmp / "bin" / "fake_q3aformal"
        self.fake.parent.mkdir()
        self.fake.write_text(f"#!{sys.executable}\n" + FAKE)
        self.fake.chmod(0o755)
        self.log = self.tmp / "argv.log"
        self.scen = self.tmp / "scenario.json"
        os.environ["FAKE_Q3A_LOG"] = str(self.log)
        os.environ["FAKE_Q3A_SCENARIO"] = str(self.scen)
        q3a._VERSION_CACHE.clear()
        (self.tmp / "proj" / "rtl").mkdir(parents=True)
        self.set_dut(DUT_SYNC)
        (self.tmp / "proj" / "rtl" / "chk.sv").write_text(CHECKER)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        q3a._VERSION_CACHE.clear()

    def set_dut(self, text: str) -> None:
        (self.tmp / "proj" / "rtl" / "counter.sv").write_text(text)

    def harness(self) -> dict:
        root = self.tmp / "proj"
        return {
            "_root": str(root),
            "_paths": {"build": str(root / "formal" / "build"), "reports": str(root / "formal" / "reports")},
            "files": {"dut": ["rtl/counter.sv"], "sva_checker": "rtl/chk.sv"},
            "design": {"top": "counter", "clock": {"signal": "i_clk", "edge": "posedge"},
                       "reset": {"signal": "i_rst_n", "active": "low", "cycles": 2},
                       "parameters": {"WIDTH": 4}},
            "formal": {"depth": 8},
            "interface": {"ports": PORTS},
        }

    def run_prop(self, pid: str, mode: str, responses: dict, cfg: dict | None = None,
                 **scen) -> dict:
        self.scen.write_text(json.dumps({"responses": responses, **scen}))
        conf = {"name": "q3aformal", "executable": str(self.fake), "engine": "pdr"}
        conf.update(cfg or {})
        return q3a.run_property(self.harness(), {"id": pid, "mode": mode, "role": mode}, conf, quiet=True)

    def calls(self) -> list[list[str]]:
        if not self.log.is_file():
            return []
        return [json.loads(l) for l in self.log.read_text().splitlines() if l.strip()]

    def prove_calls(self) -> list[list[str]]:
        return [c for c in self.calls() if c and c[0] in ("prove", "dev-prove-events", "dev-check-events")]


class MockedQ3A(_FakeQ3ABase):
    # -- assertions -------------------------------------------------------------------------

    def test_proven_with_activation_verification_and_provenance(self):
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001": {"status": "PROVEN"},
            "fv_q3a_act": {"status": "COVERED", "trace": True},
        })
        self.assertEqual(r["status"], "PROVEN", r["error"])
        self.assertEqual(r["vacuity"], "NOT_DETECTED")
        self.assertEqual(r["proof_verification"]["status"], "VERIFIED")
        prov = r["q3aformal"]
        self.assertEqual(prov["profile"], q3a.PROFILE_P0)
        self.assertEqual(prov["version"]["build_id"], "fake")
        self.assertEqual(prov["certificate_model_sha256"], "feedface")
        self.assertEqual(prov["run_configuration"]["engine"], "pdr")
        self.assertEqual(prov["proof_verification"]["status"], "VERIFIED")
        self.assertNotEqual(r["bmc"]["phase"], "bmc")
        self.assertIn("pdr", r["bmc"]["engine"])
        # No VCD next to a passing result (the waveform step would show it as a trace).
        self.assertFalse(list(Path(self.harness()["_paths"]["build"]).rglob("*.vcd")))

    def test_rerun_uses_fresh_output_directories(self):
        resp = {"fv_prp_001": {"status": "PROVEN"}, "fv_q3a_act": {"status": "COVERED"}}
        self.assertEqual(self.run_prop("PRP-001", "assert", resp)["status"], "PROVEN")
        self.assertEqual(self.run_prop("PRP-001", "assert", resp)["status"], "PROVEN")

    def test_engine_flags(self):
        self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN"},
                                            "fv_q3a_act": {"status": "COVERED"}},
                      depth=None, cfg={"pdr_max_depth": 500})
        pdr = self.prove_calls()[0]
        self.assertEqual(pdr[pdr.index("--max-depth") + 1], "128")
        self.assertIn("--timeout-ms", pdr)
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "BOUNDED_PASS"},
                                                "fv_q3a_act": {"status": "COVERED"}},
                          cfg={"engine": "bmc"})
        self.assertEqual(r["status"], "BMC_PASS", r["error"])
        bmc = [c for c in self.prove_calls() if "bmc" in c][-1]
        self.assertIn("--frames", bmc)
        self.assertNotIn("--evidence-dir", bmc)
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN"},
                                                "fv_q3a_act": {"status": "COVERED"}},
                          cfg={"engine": "induction", "induction_k": 3})
        self.assertEqual(r["status"], "PROVEN", r["error"])
        ind = [c for c in self.prove_calls() if "induction" in c][-1]
        self.assertEqual(ind[ind.index("--k") + 1], "3")
        self.assertIn("--output-prefix", ind)
        self.assertIsNotNone(r["induction"])

    def test_fail_produces_real_vcd_at_exact_path(self):
        r = self.run_prop("PRP-002", "assert", {"fv_prp_002": {"status": "FAIL", "trace": True}})
        self.assertEqual(r["status"], "FAIL")
        self.assertTrue(r["reset_rooted"])
        vcd = Path(self.harness()["_root"]) / "formal/build/q3aformal/prp_002/trace.vcd"
        self.assertTrue(vcd.is_file())
        self.assertEqual(r["trace_vcd"], "formal/build/q3aformal/prp_002/trace.vcd")
        self.assertTrue(r["counterexample"][0].startswith("trace_vcd: "))
        text = vcd.read_text()
        self.assertIn("$var wire 4", text)
        self.assertIn(" q $end", text)
        self.assertNotIn("__q3a", text)
        self.assertIn("b0001", text)

    def test_fail_not_from_reset_rechecked_rooted(self):
        r = self.run_prop("PRP-002", "assert", {
            "fv_prp_002": {"status": "FAIL", "trace": True},
            "fv_q3a_rooted@bounded": {"status": "BOUNDED_PASS"},
            "fv_q3a_act": {"status": "COVERED"},
        }, rst0="0x1")
        self.assertEqual(r["status"], "BMC_PASS")
        self.assertIn("non-reset", r["error"])
        self.assertFalse(list(Path(self.harness()["_paths"]["build"]).rglob("*.vcd")))
        r = self.run_prop("PRP-002", "assert", {
            "fv_prp_002": {"status": "FAIL", "trace": True},
            "fv_q3a_rooted": {"status": "FAIL", "trace": True},
        }, rst0="0x1")
        self.assertEqual(r["status"], "FAIL")


    def test_unrooted_fail_is_never_reported_as_fail(self):
        # Regression (Timer counter PRP-CNT-002-03 / pwm_input PRP-CAP-006-01): the only
        # counterexample starts outside reset and the reset-rooted re-check runs out of budget.
        for rooted in ({"status": "TIMEOUT"}, {"status": "RESOURCE_LIMIT"}, {"status": "SETUP_ERROR"}):
            r = self.run_prop("PRP-002", "assert", {"fv_prp_002": {"status": "FAIL", "trace": True},
                                                    "fv_q3a_rooted": rooted}, rst0="0x1")
            self.assertNotEqual(r["status"], "FAIL", rooted)
            self.assertIn(r["status"], ("TIMEOUT", "ERROR"))
            self.assertIn("non-reset", r["error"])
            self.assertIsNone(r.get("trace_vcd"))
            self.assertFalse(list(Path(self.harness()["_paths"]["build"]).rglob("*.vcd")))

    def test_rooted_bound_must_pass_the_reset_prefix(self):
        # Only bounds up to n_cycles+1 complete; n_cycles+1 already passes the prefix (2 cycles).
        r = self.run_prop("PRP-002", "assert", {
            "fv_prp_002": {"status": "FAIL", "trace": True},
            "fv_q3a_rooted@bounded": {"status": "BOUNDED_INCOMPLETE"},
            "fv_q3a_rooted@proof": {"status": "RESOURCE_LIMIT"},
            "fv_q3a_act": {"status": "COVERED"}}, rst0="0x1")
        self.assertEqual(r["status"], "BMC_PASS", r["error"])
        calls = [c for c in self.prove_calls() if "fv_q3a_chk.fv_q3a_rooted" in c and "--frames" in c]
        self.assertTrue(calls)
        self.assertEqual(calls[0][calls[0].index("--frames") + 1], "3")  # deepening starts just past reset

    def test_bounded_fallback_deepens_and_accepts_bounded_complete(self):
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001@proof": {"status": "RESOURCE_LIMIT",
                                 "extra": {"stop_detail": {"stage": "pdr_certificate", "reason": "proof_checker",
                                                           "obligation": "consecution"}}},
            "fv_prp_001@bounded": {"status": "BOUNDED_COMPLETE"},
            "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "BMC_PASS", r["error"])
        self.assertTrue(any("certificate" in n and "proof-checker" in n for n in r.get("notes", [])), r.get("notes"))
        frames = [c[c.index("--frames") + 1] for c in self.prove_calls() if "--frames" in c and "fv_q3a_chk.fv_prp_001" in c]
        self.assertGreater(len(frames), 1)
        pdr = next(c for c in self.prove_calls() if "--evidence-dir" in c)
        self.assertLessEqual(int(pdr[pdr.index("--timeout-ms") + 1]), 300 * 1000 // 2 + 1000)

    def test_bounded_fallback_skips_a_slow_shallow_depth(self):
        # Regression (015 Timer, S-015_Timer-2): event-mask BMC at frames 2-3 can be slower
        # than at frames 4+; a timeout at the first depth must not end the ladder.
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001@proof": {"status": "RESOURCE_LIMIT"},
            "fv_prp_001@bounded@2": {"status": "TIMEOUT"},
            "fv_prp_001@bounded@3": {"status": "TIMEOUT"},
            "fv_prp_001@bounded": {"status": "BOUNDED_PASS"},
            "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "BMC_PASS", r["error"])
        frames = [int(c[c.index("--frames") + 1]) for c in self.prove_calls()
                  if "--frames" in c and "fv_q3a_chk.fv_prp_001" in c]
        self.assertEqual(frames[:2], [2, 3])
        self.assertGreater(max(frames), 3)
        self.assertIn(f"deepest clean bound {max(frames)} steps", " ".join(r.get("notes") or []))

    def test_bounded_fallback_stops_at_a_rejected_depth(self):
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001@proof": {"status": "RESOURCE_LIMIT"},
            "fv_prp_001@bounded@2": {"status": "REJECTED"},
            "fv_prp_001@bounded": {"status": "BOUNDED_PASS"}})
        self.assertNotIn(r["status"], ("BMC_PASS", "PROVEN"))
        frames = [c for c in self.prove_calls() if "--frames" in c and "fv_q3a_chk.fv_prp_001" in c]
        self.assertEqual(len(frames), 1)

    def test_vacuity_detected(self):
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001": {"status": "PROVEN"},
            "fv_q3a_act": {"status": "UNREACHABLE"},
            "fv_q3a_act_free": {"status": "UNREACHABLE"},
            "fv_q3a_env_rst": {"status": "COVERED"},
        })
        self.assertEqual(r["status"], "VACUOUS_PASS")
        self.assertEqual(r["vacuity"], "DETECTED")
        self.assertEqual(r["pre_vacuity_status"], "PROVEN")
        self.assertIn("unreachable", r["error"])

    def test_vacuity_from_inconsistent_assumptions(self):
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001": {"status": "PROVEN"},
            "fv_q3a_act": {"status": "UNREACHABLE"},
            "fv_q3a_act_free": {"status": "UNREACHABLE"},
            "fv_q3a_env_rst": {"status": "UNREACHABLE"},
        })
        self.assertEqual(r["status"], "VACUOUS_PASS")
        self.assertIn("assumptions inconsistent", r["error"])
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "INCONSISTENT_MODEL_OR_ASSUMPTIONS"}})
        self.assertEqual(r["status"], "VACUOUS_PASS")

    def test_inconclusive_activation_blocks_proven(self):
        # The adapter keeps the verdict but marks vacuity INCOMPLETE ...
        r = self.run_prop("PRP-001", "assert", {
            "fv_prp_001": {"status": "PROVEN"},
            "fv_q3a_act": {"status": "RESOURCE_LIMIT"},
        }, cfg={"bounded_fallback": True})
        self.assertEqual(r["vacuity"], "INCOMPLETE")
        # ... and the run-level activation check decides: without a reached ACT-* cover
        # the assertion is never "witnessed" (activation UNCHECKED blocks signoff).
        from fv_coverage import apply_activation
        for act_status in ("TIMEOUT", "NOT_REACHED_WITHIN_BOUND"):
            prop = {**r, "id": "PRP-001", "role": "assert", "kind": "always",
                    "when": "req", "expr": "ack"}
            act = {"id": "ACT-001", "role": "cover", "kind": "cover", "expr": "req",
                   "auto": True, "activates": "PRP-001", "status": act_status}
            apply_activation([prop, act])
            self.assertNotEqual(prop["activation"]["status"], "WITNESSED", act_status)

    def test_unknown_and_budget(self):
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "UNKNOWN"}},
                          cfg={"bounded_fallback": False})
        self.assertEqual(r["status"], "ERROR")
        self.assertIn("UNKNOWN", r["error"])
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "UNKNOWN",
                                                               "extra": {"resource_limit": {"kind": "queries"}}}},
                          cfg={"bounded_fallback": False})
        self.assertEqual(r["status"], "TIMEOUT")
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "RESOURCE_LIMIT"}},
                          cfg={"bounded_fallback": False})
        self.assertEqual(r["status"], "TIMEOUT")
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001@proof": {"status": "UNKNOWN"},
                                                "fv_prp_001@bounded": {"status": "BOUNDED_PASS"},
                                                "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "BMC_PASS")

    def test_setup_error_and_unsupported(self):
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "SETUP_ERROR"}})
        self.assertEqual(r["status"], "ERROR")
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {
            "status": "UNSUPPORTED", "stderr": "Q3A_PARSE_ERROR src/counter.sv:3:9: unsupported thing",
            "extra": {"diagnostics": [{"code": "Q3A_PARSE_ERROR", "severity": "error",
                                       "message": "src/counter.sv:3:9: unsupported thing"}]}}})
        self.assertEqual(r["status"], "ERROR")
        self.assertTrue(r["error"].startswith("UNSUPPORTED_CONSTRUCT"), r["error"])
        self.assertIn("rtl/counter.sv:3:9", r["error"])

    def test_malformed_json_and_exit_mismatch(self):
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"raw": "PROVEN maybe {not json", "exit": 0}})
        self.assertEqual(r["status"], "ERROR")
        self.assertIn("unparseable", r["error"])
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN", "exit": 1, "json_exit": 1}})
        self.assertEqual(r["status"], "ERROR")
        self.assertIn("inconsistent", r["error"])
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN", "exit": 0, "json_exit": 1}})
        self.assertEqual(r["status"], "ERROR")
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "MAYBE_PROVEN", "exit": 0}})
        self.assertEqual(r["status"], "ERROR")

    def test_verification_rejected(self):
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN"},
                                                "fv_q3a_act": {"status": "COVERED"}}, verify="bad")
        self.assertEqual(r["status"], "ERROR")
        self.assertIn("re-verification", r["error"])

    # -- covers and assumptions -------------------------------------------------------------

    def test_cover_statuses(self):
        r = self.run_prop("COV-001", "cover", {"fv_cov_001": {"status": "COVERED", "trace": True}})
        self.assertEqual(r["status"], "COVERED")
        self.assertTrue((Path(self.harness()["_root"]) / r["trace_vcd"]).is_file())
        r = self.run_prop("COV-001", "cover", {"fv_cov_001": {"status": "UNREACHABLE"},
                                               "fv_q3a_cov_free": {"status": "UNREACHABLE"}})
        self.assertEqual(r["status"], "PROVEN_UNREACHABLE")
        r = self.run_prop("COV-001", "cover", {"fv_cov_001": {"status": "UNREACHABLE"},
                                               "fv_q3a_cov_free": {"status": "COVERED"}})
        self.assertEqual(r["status"], "NOT_REACHED_WITHIN_BOUND")
        r = self.run_prop("COV-001", "cover", {"fv_cov_001": {"status": "BOUNDED_COVER_MISS"},
                                               "fv_q3a_cov_free": {"status": "COVERED"}},
                          cfg={"engine": "bmc"})
        self.assertEqual(r["status"], "NOT_REACHED_WITHIN_BOUND")

    def test_cover_searches_a_bounded_witness_before_pdr(self):
        # Regression (riscv_v2 core, PRP-F07-03): PDR spent the whole 300 s budget (TIMEOUT)
        # on a cover that a 16-step bounded check reaches in 2 s; the bounded fallback after
        # PDR never ran because no time was left.
        r = self.run_prop("COV-001", "cover", {"fv_cov_001@bounded": {"status": "COVERED", "trace": True},
                                               "fv_cov_001@proof": {"status": "TIMEOUT"}})
        self.assertEqual(r["status"], "COVERED", r["error"])
        calls = [c for c in self.prove_calls() if "fv_q3a_chk.fv_cov_001" in c]
        self.assertEqual(len(calls), 1, calls)                     # PDR never ran
        self.assertIn("--frames", calls[0])
        self.assertLessEqual(int(calls[0][calls[0].index("--timeout-ms") + 1]), 30 * 1000)
        # A bounded miss leaves the rest of the budget to PDR, which decides.
        r = self.run_prop("COV-001", "cover", {"fv_cov_001@bounded": {"status": "BOUNDED_COVER_MISS"},
                                               "fv_cov_001@proof": {"status": "UNREACHABLE"},
                                               "fv_q3a_cov_free": {"status": "UNREACHABLE"}})
        self.assertEqual(r["status"], "PROVEN_UNREACHABLE", r["error"])
        # ... and when PDR is inconclusive, the clean bound is reported, not a TIMEOUT.
        r = self.run_prop("COV-001", "cover", {"fv_cov_001@bounded": {"status": "BOUNDED_COVER_MISS"},
                                               "fv_cov_001@proof": {"status": "TIMEOUT"},
                                               "fv_q3a_cov_free": {"status": "TIMEOUT"}})
        self.assertEqual(r["status"], "NOT_REACHED_WITHIN_BOUND", r["error"])
        # cover_bounded_first_s = 0 restores PDR first (bounded only after an inconclusive PDR).
        before = len(self.prove_calls())
        r = self.run_prop("COV-001", "cover", {"fv_cov_001@bounded": {"status": "COVERED"},
                                               "fv_cov_001@proof": {"status": "RESOURCE_LIMIT"}},
                          cfg={"cover_bounded_first_s": 0})
        self.assertEqual(r["status"], "COVERED", r["error"])
        first = [c for c in self.prove_calls()[before:] if "fv_q3a_chk.fv_cov_001" in c][0]
        self.assertNotIn("--frames", first)

    def test_reset_rooted_window_fits_pdr_offset_limit(self):
        # depth 64 gives a default window of 128; with a 2-sample reset prefix the
        # final sample offset must still be <= 128 (the tool rejects 129).
        import re as _re
        harness = self.harness
        def deep_harness():
            h = harness()
            h["formal"]["depth"] = 64
            return h
        self.harness = deep_harness
        try:
            r = self.run_prop("COV-001", "cover", {"fv_cov_001": {"status": "COVERED"}})
            self.assertEqual(r["status"], "COVERED", r["error"])
            chk, _, _ = self._generated("COV-001")
            m = _re.search(r"##\[0:(\d+)\]", chk)
            self.assertIsNotNone(m, chk)
            prefix = chk[:m.start()].count("##1")
            self.assertLessEqual(prefix + int(m.group(1)), q3a.PDR_MAX_DEPTH_LIMIT, chk)
            self.assertEqual(int(m.group(1)), q3a.PDR_MAX_DEPTH_LIMIT - prefix)
        finally:
            self.harness = harness
        self.assertEqual(q3a.seq_span("a ##[2:4] b [*3]"), 6)
        self.assertIsNone(q3a.seq_span("a |-> ##[1:$] b"))

    def test_assumption_statuses(self):
        r = self.run_prop("ASM-001", "assume", {"fv_q3a_act": {"status": "COVERED", "trace": True}})
        self.assertEqual(r["status"], "ASSUMED")
        r = self.run_prop("ASM-001", "assume", {"fv_q3a_act": {"status": "UNREACHABLE"},
                                                "fv_q3a_env_rst": {"status": "UNREACHABLE"}})
        self.assertEqual(r["status"], "VACUOUS")
        self.assertEqual(r["error"], "assumptions inconsistent")
        r = self.run_prop("ASM-001", "assume", {"fv_q3a_act": {"status": "INCONSISTENT_MODEL_OR_ASSUMPTIONS"}})
        self.assertEqual(r["status"], "VACUOUS")
        self.assertEqual(r["error"], "assumptions inconsistent")
        r = self.run_prop("ASM-001", "assume", {"fv_q3a_act": {"status": "UNREACHABLE"},
                                                "fv_q3a_env_rst": {"status": "COVERED"},
                                                "fv_q3a_act_free": {"status": "UNREACHABLE"}})
        self.assertEqual(r["status"], "VACUOUS")
        # The assumption is a constraint in every check, never a prove target.
        targets = [c[c.index("--property") + 1] for c in self.prove_calls()]
        self.assertNotIn("fv_q3a_chk.fv_asm_001", targets)

    # -- project generation and profiles -------------------------------------------------------

    def _generated(self, pid: str) -> tuple[str, str, str]:
        proj = Path(self.harness()["_root"]) / "formal/build/q3aformal" / q3a.sanitize(pid).lower() / "project"
        label = "fv_" + q3a.sanitize(pid).lower()
        return ((proj / "src" / f"checker_{label}.sv").read_text(),
                (proj / "src" / "fv_q3a_top.sv").read_text(), (proj / f"{label}.q3a").read_text())

    def test_isolation_parameters_and_reset_model(self):
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN"},
                                                "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "PROVEN")
        chk, top, man = self._generated("PRP-001")
        self.assertNotIn("fv_prp_junk", chk)
        self.assertNotIn("fv_prp_002", chk)
        self.assertNotIn("$error", chk)
        self.assertIn("fv_asm_001: assume property", chk)
        self.assertIn("fv_q3a_rst_mono_0: assume property", chk)
        self.assertIn("$past(1'b1) && ", chk)
        self.assertNotIn("fv_q3a_act", chk)  # helpers live in their own projects
        self.assertIn("counter #(.WIDTH(4)) fv_q3a_dut", top)
        self.assertIn("option profile Q3A-P0-R0.9.1", man)
        self.assertNotIn("bind", chk + top)
        self.assertEqual(r["reset_model"]["reset_cycles"], 2)

    def test_profile_selection(self):
        resp = {"fv_prp_dis": {"status": "PROVEN"}, "fv_q3a_act": {"status": "COVERED"}}
        r = self.run_prop("PRP-DIS", "assert", resp)
        self.assertEqual(r["q3aformal"]["profile"], q3a.PROFILE_EVENT)
        self.assertIn("disable iff", r["q3aformal"]["profile_reasons"])
        self.assertTrue(any(c[0] == "dev-prove-events" for c in self.prove_calls()))
        self.assertTrue(all("--memory-mib" in c for c in self.prove_calls() if c[0].startswith("dev-")))
        r = self.run_prop("PRP-ROSE", "assert", {"fv_prp_rose": {"status": "PROVEN"},
                                                 "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["q3aformal"]["profile"], q3a.PROFILE_SAMPLED)
        self.set_dut(DUT_ASYNC)
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN"},
                                                "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["q3aformal"]["profile"], q3a.PROFILE_EVENT)
        self.assertEqual(r["status"], "PROVEN")
        q3a._VERSION_CACHE.clear()
        r = self.run_prop("PRP-001", "assert", {"fv_prp_001": {"status": "PROVEN"}},
                          version={"schema_version": 1, "build_id": "base", "build_configuration": "Release"})
        self.assertEqual(r["status"], "ERROR")
        self.assertTrue(r["error"].startswith("UNSUPPORTED_CONSTRUCT"), r["error"])
        self.assertIn("Q3A_ENABLE_DEVELOPMENT_EVENT_MASK", r["error"])

    def test_missing_executable(self):
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = str(self.tmp / "nothing")
        try:
            with self.assertRaises(FvError) as cm:
                q3a.run_property(self.harness(), {"id": "PRP-001", "mode": "assert"},
                                 {"executable": "no-such-q3a"}, quiet=True)
            self.assertTrue(str(cm.exception).startswith("BACKEND_UNAVAILABLE:"))
            with self.assertRaises(FvError):
                q3a.resolve_executable({})
            self.assertFalse(q3a.available())
        finally:
            os.environ["PATH"] = old

    def test_parsers(self):
        obj, err = q3a.parse_result_json('{"status":"PROVEN","exit_code":0}')
        self.assertEqual(obj["status"], "PROVEN")
        for bad in ("", "PROVEN", '{"status":"PROVEN"}\n{"status":"FAIL","exit_code":0}',
                    '{"exit_code":0}', '[1]'):
            self.assertIsNone(q3a.parse_result_json(bad)[0], bad)
        clk, dis, body = q3a.split_property("@(posedge c) disable iff (!r) (a && b) |=> c")
        self.assertEqual((clk, dis), ("posedge c", "!r"))
        self.assertEqual(q3a.split_implication(body), ("(a && b)", "|=>", "c"))
        self.assertEqual(q3a.split_implication("(x |-> y)"), ("x", "|->", "y"))
        self.assertEqual(q3a.split_implication("a ##1 b")[0], None)
        parsed = q3a.parse_checker(CHECKER)
        self.assertEqual(parsed["ports"], ["i_clk", "i_rst_n", "i_inc", "q"])
        self.assertEqual([i["label"] for i in parsed["items"]][:3], ["fv_asm_001", "fv_prp_001", "fv_prp_002"])
        pv = parsed_pv = q3a.parse_checker(CHECKER.replace(
            ");\n  // ASM-001", ");\n  logic fv_pv;\n  initial fv_pv = 1'b0;\n  always @(posedge i_clk) fv_pv <= 1'b1;\n"
            "  // ASM-001").replace("((i_rst_n && !i_inc))", "((fv_pv && i_rst_n && !i_inc))"))
        self.assertIn("$past(1'b1) && i_rst_n", pv["items"][1]["inner"])
        self.assertNotIn("initial", parsed_pv["decls"])


DUT_2CLK = """module dual (
  input logic clk_a, input logic rst_a_n, input logic clk_b, input logic rst_b,
  input logic i_req, output logic o_ack);
  logic req_a, s1, s2, ack;
  always_ff @(posedge clk_a or negedge rst_a_n) if (!rst_a_n) req_a <= 1'b0; else if (i_req) req_a <= 1'b1;
  always_ff @(posedge clk_b) if (rst_b) begin s1 <= 1'b0; s2 <= 1'b0; ack <= 1'b0; end
                             else begin s1 <= req_a; s2 <= s1; if (s2) ack <= 1'b1; end
  assign o_ack = ack;
endmodule
"""

CHK_2CLK = """module fv_sva_checker (
  input logic clk_a,
  input logic rst_a_n,
  input logic clk_b,
  input logic rst_b,
  input logic i_req,
  input logic o_ack,
  input logic fv_pick
);
  // PRP-A [REQ-1] domain a
  fv_prp_a: assert property (
    @(posedge clk_a) disable iff (!rst_a_n)
    i_req |=> 1'b1
  );
  // XD-1 [REQ-2] cross-domain response
  fv_xd_1: assert property (
    @(posedge clk_a) disable iff ((!rst_a_n) || (rst_b))
    (i_req)
      |=> @(posedge clk_b) ##[0:3] (o_ack)
  ) else $error("formal-sva: XD-1 failed");
  // COV-B [REQ-3] domain b cover
  fv_cov_b: cover property (
    @(posedge clk_b) disable iff (rst_b)
    o_ack
  );
endmodule
"""

PORTS_2CLK = [
    {"name": "clk_a", "direction": "input", "width": 1, "dims": []},
    {"name": "rst_a_n", "direction": "input", "width": 1, "dims": []},
    {"name": "clk_b", "direction": "input", "width": 1, "dims": []},
    {"name": "rst_b", "direction": "input", "width": 1, "dims": []},
    {"name": "i_req", "direction": "input", "width": 1, "dims": []},
    {"name": "o_ack", "direction": "output", "width": 1, "dims": []},
]


class MockedMultiDomain(_FakeQ3ABase):
    def setUp(self) -> None:
        super().setUp()
        (self.tmp / "proj" / "rtl" / "counter.sv").write_text(DUT_2CLK)
        (self.tmp / "proj" / "rtl" / "chk.sv").write_text(CHK_2CLK)

    def harness(self, **design_extra) -> dict:
        h = super().harness()
        h["design"] = {
            "top": "dual", "clock": {"signal": "clk_a", "edge": "posedge"},
            "reset": {"signal": "rst_a_n", "active": "low", "cycles": 2},
            "clocks": [{"name": "ca", "signal": "clk_a", "edge": "posedge"},
                       {"name": "cb", "signal": "clk_b", "edge": "posedge"}],
            "resets": [{"name": "rst_a", "signal": "rst_a_n", "active": "low", "kind": "async", "cycles": 2,
                        "clock": "ca", "release_after": ["rst_b"]},
                       {"name": "rst_b", "signal": "rst_b", "active": "high", "kind": "sync", "cycles": 3,
                        "clock": "cb"}],
        }
        h["design"].update(design_extra)
        h["interface"] = {"ports": PORTS_2CLK}
        return h

    def run_md(self, pid: str, mode: str, responses: dict, design_extra: dict | None = None, **kw) -> dict:
        self.scen.write_text(json.dumps({"responses": responses, **kw}))
        conf = {"name": "q3aformal", "executable": str(self.fake), "engine": "pdr"}
        return q3a.run_property(self.harness(**(design_extra or {})),
                                {"id": pid, "mode": mode, "role": mode, "oracle_inputs": ["fv_pick"]},
                                conf, quiet=True)

    def gen(self, pid: str, label: str) -> str:
        proj = Path(self.harness()["_root"]) / "formal/build/q3aformal" / q3a.sanitize(pid).lower() / "project"
        return (proj / "src" / f"checker_{label}.sv").read_text()

    def test_per_domain_reset_prefix_and_sequencing(self):
        r = self.run_md("PRP-A", "assert", {"fv_prp_a": {"status": "PROVEN"},
                                            "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "PROVEN", r["error"])
        self.assertEqual(r["q3aformal"]["profile"], q3a.PROFILE_EVENT)
        act = self.gen("PRP-A", "fv_q3a_act")
        # rst_b counted in clk_b edges (toggle flop observed from clk_a), held 3 samples;
        # rst_a waits for rst_b: held 4 samples and its last held sample sees rst_b released.
        self.assertIn("always_ff @(posedge clk_b) fv_q3a_tg_clk_b <= !fv_q3a_tg_clk_b;", act)
        self.assertEqual(act.count("($past(fv_q3a_tg_clk_b) != fv_q3a_tg_clk_b)"), 3)
        self.assertIn("((!rst_a_n) && (!rst_b)) ##[0:", act)
        self.assertIn("fv_q3a_rst_order_0_rst_b_0: assume property", act)
        self.assertIn("fv_q3a_rl_0 |-> (!rst_b)", act)
        # step-exact monotonic reset flops sampled on every clock
        self.assertIn("always_ff @(posedge clk_b or posedge rst_b) if (rst_b) fv_q3a_ra_1 <= fv_q3a_rl_1;", act)
        self.assertIn("@(posedge clk_b) fv_q3a_rl_0 |-> (rst_a_n)", act)
        prefix = {d["reset"]: d for d in r["reset_model"]["per_domain_prefix"]}
        self.assertEqual(prefix["rst_b"]["clock"], "clk_b")
        self.assertEqual(prefix["rst_b"]["cycles"], 3)
        self.assertEqual(prefix["rst_a_n"]["release_after"], ["rst_b"])
        self.assertEqual(prefix["rst_a_n"]["held_for_check_samples"], 4)

    def test_cross_domain_encoding(self):
        r = self.run_md("XD-1", "assert", {"fv_xd_1": {"status": "PROVEN"},
                                           "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "PROVEN", r["error"])
        self.assertEqual(r["cross_domain"]["window_dst_edges"], [1, 4])
        chk = self.gen("XD-1", "fv_xd_1")
        self.assertNotIn("@(posedge clk_b) ##", chk)  # no multi-clock sequence reaches the tool
        self.assertIn("always_ff @(posedge clk_a) fv_q3a_xd_src <= fv_q3a_xd_src ^ (fv_q3a_pick && (i_req)", chk)
        self.assertIn("always_ff @(posedge clk_b) fv_q3a_xd_dst <= fv_q3a_xd_src;", chk)
        self.assertIn("fv_xd_1: assert property (@(posedge clk_b) disable iff ((!rst_a_n) || (rst_b))", chk)
        self.assertIn("|-> ##[0:3] ((o_ack))", chk)
        self.assertIn("fv_q3a_xq_0", chk)  # reset between trigger and first dst edge cancels
        act = self.gen("XD-1", "fv_q3a_act")
        self.assertIn("cover property (@(posedge clk_a)", act)  # activation = trigger in source domain
        top = (Path(self.harness()["_root"]) / "formal/build/q3aformal/xd_1/project/src/fv_q3a_top.sv").read_text()
        self.assertIn("input logic fv_q3a_pick", top)
        self.assertIn("input logic fv_pick", top)  # renderer oracle port stays a free input
        targets = [c[c.index("--property") + 1] for c in self.prove_calls()]
        self.assertIn("fv_q3a_chk.fv_xd_1", targets)

    def test_cross_domain_fail_and_unsupported_forms(self):
        r = self.run_md("XD-1", "assert", {"fv_xd_1": {"status": "FAIL", "trace": True},
                                           "fv_q3a_rooted": {"status": "FAIL", "trace": True}})
        self.assertEqual(r["status"], "FAIL")
        self.assertTrue(r["trace_vcd"].endswith("xd_1/trace.vcd"))
        (self.tmp / "proj" / "rtl" / "chk.sv").write_text(CHK_2CLK.replace("(i_req)\n      |=>", "$rose(i_req)\n      |=>"))
        r = self.run_md("XD-1", "assert", {"fv_xd_1": {"status": "PROVEN"}})
        self.assertEqual(r["status"], "ERROR")
        self.assertTrue(r["error"].startswith("UNSUPPORTED_CONSTRUCT"), r["error"])

    def test_derived_clock_refused(self):
        r = self.run_md("PRP-A", "assert", {"fv_prp_a": {"status": "PROVEN"}},
                        design_extra={"derived_clocks": [{"signal": "clk_b", "source_signal": "clk_a",
                                                          "divide_by": 2}]})
        self.assertEqual(r["status"], "ERROR")
        self.assertTrue(r["error"].startswith("UNSUPPORTED_CONSTRUCT: derived clock"), r["error"])
        self.assertEqual(self.prove_calls(), [])

    def test_reset_specs_and_rooted_trace_check(self):
        specs = {s["signal"]: s for s in q3a.reset_specs(self.harness(), {})}
        self.assertEqual(specs["rst_a_n"]["hold"], 4)
        self.assertEqual(specs["rst_b"]["clock"], "clk_b")
        bad = self.harness(resets=[{"name": "x", "signal": "rst_a_n", "release_after": ["y"]},
                                   {"name": "y", "signal": "rst_b", "active": "high", "release_after": ["x"]}])
        with self.assertRaises(q3a.Q3AConstructError):
            q3a.reset_specs(bad, {})
        run = q3a._Run(self.harness(), {"id": "PRP-A"}, {}, None, None, None, True)
        run.resets = list(specs.values())
        tr = {"frames": 7, "values": {"rst_a_n": ["0x0"] * 6 + ["0x1"], "rst_b": ["0x1"] * 5 + ["0x0"] * 2},
              "events": {"clk_a": ["0x1"] * 7, "clk_b": ["0x1", "0x0", "0x1", "0x0", "0x1", "0x1", "0x1"]}}
        self.assertTrue(run.reset_rooted(tr))
        tr["events"]["clk_b"] = ["0x1", "0x0", "0x0", "0x0", "0x0", "0x1", "0x1"]  # too few clk_b edges in reset
        self.assertFalse(run.reset_rooted(tr))
        tr["events"]["clk_b"] = ["0x1"] * 7
        tr["values"]["rst_a_n"] = ["0x0", "0x0", "0x1", "0x1", "0x1", "0x1", "0x1"]  # released before rst_b
        self.assertFalse(run.reset_rooted(tr))


CHK_MODELS = """module fv_sva_checker (
  input logic i_clk,
  input logic i_rst_n,
  input logic i_inc,
  input logic [3:0] q
);
  // spec model: expected count
  logic [3:0] m_exp;
  // spec model: increment seen last cycle
  logic m_last_inc;
  initial m_exp = 0;
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) m_exp <= 0;
    else m_exp <= (i_inc ? m_exp + 4'd1 : m_exp);
  end
  logic fv_mh_m_last_inc_i_inc;
  initial fv_mh_m_last_inc_i_inc = '0;
  always_ff @(posedge i_clk) begin
    fv_mh_m_last_inc_i_inc <= i_inc;
  end
  initial m_last_inc = 0;
  always_ff @(posedge i_clk or negedge i_rst_n) begin
    if (!i_rst_n) m_last_inc <= 0;
    else m_last_inc <= (fv_mh_m_last_inc_i_inc);
  end
  logic m_free;
  initial m_free = 1'b0;
  always_ff @(posedge i_clk) m_free <= !m_free;
  // PRP-M1 [REQ-1] q tracks the model
  fv_prp_m1: assert property (
    @(posedge i_clk) disable iff (!i_rst_n)
    (q == m_exp)
  ) else $error("formal-sva: PRP-M1 failed");
  // PRP-M2 [REQ-2] uses the history-based model
  fv_prp_m2: assert property (
    @(posedge i_clk) disable iff (!i_rst_n)
    m_last_inc |-> (q != 4'd0)
  );
  // PRP-M3 [REQ-3] model without reset that depends on its own initial value
  fv_prp_m3: assert property (
    @(posedge i_clk)
    (m_free || !m_free)
  );
endmodule
"""


class MockedModelsAndBlocks(_FakeQ3ABase):
    def setUp(self) -> None:
        super().setUp()
        self.set_dut(DUT_ASYNC)
        (self.tmp / "proj" / "rtl" / "chk.sv").write_text(CHK_MODELS)

    def gen(self, pid: str) -> str:
        label = "fv_" + q3a.sanitize(pid).lower()
        proj = Path(self.harness()["_root"]) / "formal/build/q3aformal" / q3a.sanitize(pid).lower() / "project"
        return (proj / "src" / f"checker_{label}.sv").read_text()

    def test_models_are_sliced_per_check_and_initials_dropped(self):
        r = self.run_prop("PRP-M1", "assert", {"fv_prp_m1": {"status": "PROVEN"},
                                               "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "PROVEN", r["error"])
        chk = self.gen("PRP-M1")
        self.assertIn("m_exp <= (i_inc ? m_exp + 4'd1 : m_exp);", chk)
        self.assertNotIn("m_last_inc", chk)           # unused model not included
        self.assertNotIn("m_free", chk)
        self.assertNotRegex(chk, r"\binitial\s+\w+\s*=")
        self.assertTrue(any("initial values dropped" in n and "m_exp" in n for n in r.get("notes", [])))
        self.assertEqual(r["q3aformal"]["profile"], q3a.PROFILE_EVENT)
        self.assertIn("asynchronous reset in checker / spec-model logic", r["q3aformal"]["profile_reasons"])

    def test_model_dependencies_follow_history_registers(self):
        r = self.run_prop("PRP-M2", "assert", {"fv_prp_m2": {"status": "PROVEN"},
                                               "fv_q3a_act": {"status": "COVERED"}})
        self.assertEqual(r["status"], "PROVEN", r["error"])
        chk = self.gen("PRP-M2")
        self.assertIn("fv_mh_m_last_inc_i_inc <= i_inc;", chk)
        self.assertIn("m_last_inc <= (fv_mh_m_last_inc_i_inc);", chk)
        self.assertNotIn("m_exp", chk)
        # the activation cover of the same property carries the model too
        proj = Path(self.harness()["_root"]) / "formal/build/q3aformal/prp_m2/project"
        self.assertIn("m_last_inc <=", (proj / "src" / "checker_fv_q3a_act.sv").read_text())

    def test_model_needing_initial_value_is_refused(self):
        r = self.run_prop("PRP-M3", "assert", {"fv_prp_m3": {"status": "PROVEN"}})
        self.assertEqual(r["status"], "ERROR")
        self.assertTrue(r["error"].startswith("UNSUPPORTED_CONSTRUCT"), r["error"])
        self.assertIn("m_free", r["error"])
        self.assertEqual(self.prove_calls(), [])

    def test_statement_helpers(self):
        stmts = q3a.split_statements(q3a._blank_comments(CHK_MODELS.split(");", 1)[1].split("// PRP-M1")[0]))
        self.assertTrue(any(s.startswith("always_ff @(posedge i_clk or negedge i_rst_n) begin") for s in stmts))
        self.assertEqual(q3a.stmt_defs("logic [3:0] a, b;"), {"a", "b"})
        self.assertIn("m_exp", q3a.stmt_defs("always_ff @(posedge c) begin if (!r) m_exp <= 0; else m_exp <= 1; end"))
        kept = q3a.slice_statements(stmts, "q == m_exp")
        self.assertTrue(all("m_last_inc" not in s for s in kept))

    def test_block_level_source_pruning_and_defines(self):
        root = self.tmp / "proj"
        (root / "rtl" / "unused.sv").write_text("module unused_top(input logic a); this is not SV; endmodule\n")
        (root / "rtl" / "leaf.sv").write_text("module leaf #(parameter int W = 1) (input logic i, output logic o);\n"
                                              "`ifdef VLSIT_SYNTHESIS\n  assign o = i;\n`else\n  initial $display(1);\n"
                                              "`endif\nendmodule\n")
        (root / "rtl" / "pkg.sv").write_text("package p_pkg; localparam int X = 1; endpackage\n")
        (root / "rtl" / "counter.sv").write_text(DUT_SYNC.replace(
            "endmodule", "  logic t;\n  leaf #(.W(2)) u_leaf (.i(i_inc), .o(t));\nendmodule"))
        (root / "rtl" / "chk.sv").write_text(CHECKER)
        h = self.harness()
        h["files"]["dut"] = ["rtl/pkg.sv", "rtl/unused.sv", "rtl/leaf.sv", "rtl/counter.sv"]
        h["files"]["defines"] = ["SYNTHESIS", "VLSIT_SYNTHESIS", "DEPTH=4"]
        self.scen.write_text(json.dumps({"responses": {"fv_prp_001": {"status": "PROVEN"},
                                                       "fv_q3a_act": {"status": "COVERED"}}}))
        r = q3a.run_property(h, {"id": "PRP-001", "mode": "assert"},
                             {"executable": str(self.fake), "engine": "pdr"}, quiet=True)
        self.assertEqual(r["status"], "PROVEN", r["error"])
        sel = r["q3aformal"]["source_selection"]
        self.assertEqual(sel["pruned"], ["rtl/unused.sv"])
        self.assertIn("rtl/pkg.sv", sel["kept"])
        man = Path(root / r["q3aformal"]["manifest"]).read_text()
        self.assertIn("define SYNTHESIS", man)
        self.assertIn("define VLSIT_SYNTHESIS", man)
        self.assertIn("define DEPTH 4", man)
        self.assertNotIn("unused.sv", man)
        self.assertLess(man.index("pkg.sv"), man.index("leaf.sv"))
        self.assertIn("counter #(.WIDTH(4)) fv_q3a_dut",
                      (root / "formal/build/q3aformal/prp_001/project/src/fv_q3a_top.sv").read_text())


@unittest.skipUnless(shutil.which("q3aformal-sourcecheck") or shutil.which("q3aformal"),
                     "q3aformal not on PATH")
class LiveQ3A(unittest.TestCase):
    def _fv(self, *args: str) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env["FV_ALLOW_MISSING_SVA_APPROVAL"] = "1"
        return subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(SKILL),
                              capture_output=True, text=True, env=env, timeout=900)

    def _copy(self, td: str, name: str) -> Path:
        dst = Path(td) / name
        shutil.copytree(SKILL / "examples" / name, dst)
        for sub in ("build", "results", "reports"):
            shutil.rmtree(dst / "formal" / sub, ignore_errors=True)
        return dst

    def test_counter_pass_and_wrong_contract_fail(self):
        with tempfile.TemporaryDirectory() as td:
            proj = self._copy(td, "counter")
            design = proj / "formal" / "design.json"
            r = self._fv("run", "--design", str(design), "--backend", "q3aformal", "--jobs", "2")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            res = json.loads((proj / "formal/results/formal_results.json").read_text())
            statuses = {p["id"]: p["status"] for p in res["properties"]}
            self.assertEqual(res["summary"]["overall"], "PASS", statuses)
            self.assertTrue(any(s == "PROVEN" for s in statuses.values()), statuses)
            for p in res["properties"]:
                if p["status"] == "PROVEN":
                    self.assertEqual(p["q3aformal"]["proof_verification"]["status"], "VERIFIED")
                    self.assertTrue(p["q3aformal"]["certificate_model_sha256"])
            r = self._fv("run", "--design", str(design), "--backend", "q3aformal", "--jobs", "1",
                         "--contract", str(proj / "formal/schemas/formal_contract_fail.json"))
            self.assertNotEqual(r.returncode, 0)
            res = json.loads((proj / "formal/results/formal_results.json").read_text())
            fails = [p for p in res["properties"] if p["status"] == "FAIL"]
            self.assertTrue(fails, [p["status"] for p in res["properties"]])
            vcd = proj / fails[0]["trace_vcd"]
            self.assertTrue(vcd.is_file())
            self.assertIn("$enddefinitions", vcd.read_text())

    def test_dual_clock_event_profile(self):
        with tempfile.TemporaryDirectory() as td:
            proj = self._copy(td, "dual_clock")
            r = self._fv("run", "--design", str(proj / "formal/design.json"), "--backend", "q3aformal",
                         "--jobs", "2")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            res = json.loads((proj / "formal/results/formal_results.json").read_text())
            self.assertEqual(res["summary"]["overall"], "PASS")
            self.assertTrue(all(p["q3aformal"]["profile"] == q3a.PROFILE_EVENT for p in res["properties"]))


    def test_dual_clock_cross_domain_windows(self):
        with tempfile.TemporaryDirectory() as td:
            proj = self._copy(td, "dual_clock")
            cpath = proj / "formal/schemas/formal_contract.json"
            c = json.loads(cpath.read_text())
            ev = next(p for p in c["properties"] if p["id"] == "PRP-REQ-004-01")["evidence"]
            for pid, mx in (("XD-REQ-004-01", 4), ("XD-REQ-004-02", 2)):
                c["properties"].append({"id": pid, "req": "REQ-004", "title": "cross-domain ack window",
                                        "kind": "response", "role": "assert", "trigger": "i_req",
                                        "response": "o_ack", "min_delay": 1, "max_delay": mx,
                                        "clock": "clk_a", "reset": "rst_a", "response_domain": "b",
                                        "severity": "error", "evidence": ev})
            for r in c["requirements"]:
                if r["id"] == "REQ-004":
                    r["properties"] = list(r.get("properties") or []) + ["XD-REQ-004-01", "XD-REQ-004-02"]
            cpath.write_text(json.dumps(c, indent=2))
            r = self._fv("run", "--design", str(proj / "formal/design.json"), "--backend", "q3aformal",
                         "--jobs", "2")
            res = json.loads((proj / "formal/results/formal_results.json").read_text())
            by = {p["id"]: p for p in res["properties"]}
            self.assertEqual(by["XD-REQ-004-01"]["status"], "PROVEN", by["XD-REQ-004-01"].get("error"))
            self.assertEqual(by["XD-REQ-004-02"]["status"], "FAIL")
            self.assertTrue(by["XD-REQ-004-02"]["reset_rooted"])
            self.assertTrue((proj / by["XD-REQ-004-02"]["trace_vcd"]).is_file())
            prefix = {d["reset"]: d for d in by["XD-REQ-004-01"]["reset_model"]["per_domain_prefix"]}
            self.assertEqual(prefix["rst_b_n"]["clock"], "clk_b")
            self.assertEqual(prefix["rst_b_n"]["cycles"], 3)

    def test_cdc_handshake_with_reset_sequencing(self):
        if not (SKILL / "examples" / "cdc_handshake").is_dir():
            self.skipTest("cdc_handshake example not present")
        with tempfile.TemporaryDirectory() as td:
            proj = self._copy(td, "cdc_handshake")
            dpath = proj / "formal/design.json"
            d = json.loads(dpath.read_text())
            for r in d.get("resets") or []:
                if r.get("name") == "rst_a":
                    r["release_after"] = ["rst_b"]
            dpath.write_text(json.dumps(d, indent=2))
            r = self._fv("run", "--design", str(dpath), "--backend", "q3aformal", "--jobs", "2")
            self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
            res = json.loads((proj / "formal/results/formal_results.json").read_text())
            statuses = {p["id"]: p["status"] for p in res["properties"]}
            self.assertNotIn("FAIL", statuses.values())
            self.assertNotIn("ERROR", statuses.values())
            p = res["properties"][0]
            prefix = {x["reset"]: x for x in p["reset_model"]["per_domain_prefix"]}
            self.assertEqual(prefix["rst_a_n"]["release_after"], ["rst_b"])


    @unittest.skipUnless(Path("/Users/nguyendactam/Git_repo/VLSIT_OPEN_IP_CORE/015_Timer/rtl/filelist.f").is_file(),
                         "Timer IP not present")
    def test_block_level_timer_counter(self):
        import fv_common
        fl = "/Users/nguyendactam/Git_repo/VLSIT_OPEN_IP_CORE/015_Timer/rtl/filelist.f"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "rtl").mkdir()
            (root / "rtl" / "chk.sv").write_text(textwrap.dedent("""\
                module fv_sva_checker (
                  input logic i_clk_timer, input logic i_rst_n_timer, input logic i_enable,
                  input logic i_dir_down, input logic [31:0] i_period_shadow,
                  input logic [15:0] i_prescale_shadow, input logic i_period_commit,
                  input logic i_prescale_commit, input logic [31:0] o_count, input logic o_tick,
                  input logic o_update_event
                );
                  // TC-HOLD
                  fv_tc_hold: assert property (@(posedge i_clk_timer) disable iff (!i_rst_n_timer)
                    (!i_enable) |=> (o_count == $past(o_count))) else $error("hold");
                  // TC-COV
                  fv_tc_cov: cover property (@(posedge i_clk_timer) disable iff (!i_rst_n_timer)
                    (o_update_event && i_dir_down));
                  // spec model: active period
                  logic [31:0] m_period;
                  initial m_period = 0;
                  always_ff @(posedge i_clk_timer or negedge i_rst_n_timer) begin
                    if (!i_rst_n_timer) m_period <= 0;
                    else m_period <= ((o_update_event && i_period_commit) ? i_period_shadow : m_period);
                  end
                  // TC-MODEL (regression of PRP-CNT-002-03: unrooted counterexample, costly rooted check)
                  fv_tc_model: assert property (@(posedge i_clk_timer) disable iff (!i_rst_n_timer)
                    (o_update_event && !i_dir_down) |-> (o_count == m_period));
                endmodule
                """))
            src = fv_common.parse_filelist(fl, str(root))

            def port(n, d, w=1):
                return {"name": n, "direction": d, "width": w, "dims": [f"[{w - 1}:0]"] if w > 1 else []}
            ports = [port("i_clk_timer", "input"), port("i_rst_n_timer", "input"), port("i_enable", "input"),
                     port("i_dir_down", "input"), port("i_period_shadow", "input", 32),
                     port("i_prescale_shadow", "input", 16), port("i_period_commit", "input"),
                     port("i_prescale_commit", "input"), port("o_count", "output", 32),
                     port("o_tick", "output"), port("o_update_event", "output")]
            h = {"_root": str(root), "_paths": {"build": str(root / "build"), "reports": str(root / "rep")},
                 "files": {"dut": src["sources"], "include_dirs": src["include_dirs"],
                           "defines": ["SYNTHESIS", "VLSIT_SYNTHESIS"], "sva_checker": "rtl/chk.sv"},
                 "design": {"top": "m_vlsit_timer_counter", "clock": {"signal": "i_clk_timer"},
                            "reset": {"signal": "i_rst_n_timer", "active": "low", "kind": "async", "cycles": 2},
                            "parameters": {"PARA_COUNTER_WIDTH": 32}},
                 "formal": {"depth": 12}, "interface": {"ports": ports}}
            cfg = {"name": "q3aformal", "engine": "pdr", "timeout_s": 300}
            hold = q3a.run_property(h, {"id": "TC-HOLD", "mode": "assert"}, cfg, quiet=True)
            self.assertEqual(hold["status"], "PROVEN", hold["error"])
            sel = hold["q3aformal"]["source_selection"]
            self.assertEqual([Path(k).name for k in sel["kept"]], ["m_vlsit_timer_counter.sv"])
            self.assertIn("define VLSIT_SYNTHESIS", hold["q3aformal"]["defines"])
            cov = q3a.run_property(h, {"id": "TC-COV", "mode": "cover"}, cfg, quiet=True)
            self.assertEqual(cov["status"], "COVERED", cov["error"])
            mdl = q3a.run_property(h, {"id": "TC-MODEL", "mode": "assert"}, dict(cfg, timeout_s=120), quiet=True)
            self.assertNotEqual(mdl["status"], "FAIL", mdl["error"])
            self.assertIn(mdl["status"], ("BMC_PASS", "TIMEOUT"), mdl["error"])

    def test_counter_with_spec_models(self):
        import fv_render
        if not hasattr(fv_render, "resolve_models"):
            self.skipTest("renderer has no spec-model support yet")
        with tempfile.TemporaryDirectory() as td:
            proj = self._copy(td, "counter")
            cpath = proj / "formal/schemas/formal_contract.json"
            c = json.loads(cpath.read_text())
            ev = next(p for p in c["properties"] if p["id"] == "PRP-REQ-004-01")["evidence"]
            c["models"] = [
                {"name": "m_exp", "width": 4, "reset_value": 0, "next": "i_inc ? m_exp + 4'd1 : m_exp",
                 "description": "expected counter value per the spec"},
                {"name": "m_last_inc", "width": 1, "reset_value": 0, "next": "prev(i_inc)",
                 "description": "increment request seen one cycle earlier"}]
            c["properties"] += [
                {"id": "PRP-MDL-01", "req": "REQ-004", "feature": "F02", "title": "q matches the spec model",
                 "kind": "always", "role": "assert", "expr": "q == m_exp", "severity": "error", "evidence": ev},
                {"id": "PRP-MDL-02", "req": "REQ-004", "feature": "F02", "title": "deliberately wrong",
                 "kind": "always", "role": "assert", "expr": "m_last_inc == 1'b0", "severity": "error",
                 "evidence": ev},
                {"id": "COV-MDL-01", "req": "REQ-004", "feature": "F02", "title": "model reaches 3",
                 "kind": "cover", "role": "cover", "expr": "m_exp == 4'd3", "severity": "info", "evidence": ev}]
            for r in c["requirements"]:
                if r["id"] == "REQ-004":
                    r["properties"] = list(r.get("properties") or []) + ["PRP-MDL-01", "PRP-MDL-02", "COV-MDL-01"]
            cpath.write_text(json.dumps(c, indent=2))
            self._fv("run", "--design", str(proj / "formal/design.json"), "--backend", "q3aformal", "--jobs", "2")
            res = json.loads((proj / "formal/results/formal_results.json").read_text())
            by = {p["id"]: p for p in res["properties"]}
            self.assertIn(by["PRP-MDL-01"]["status"], ("PROVEN", "BMC_PASS"), by["PRP-MDL-01"].get("error"))
            self.assertEqual(by["PRP-MDL-02"]["status"], "FAIL")
            self.assertTrue(by["PRP-MDL-02"]["reset_rooted"])
            self.assertEqual(by["COV-MDL-01"]["status"], "COVERED")
            chk = (proj / "formal/build/q3aformal/prp_mdl_01/project/src/checker_fv_prp_mdl_01.sv").read_text()
            self.assertIn("m_exp <=", chk)
            self.assertNotIn("m_last_inc", chk)

    def test_direct_p0_vacuity_and_unreachable(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "rtl").mkdir()
            (root / "rtl" / "counter.sv").write_text(DUT_SYNC)
            (root / "rtl" / "chk.sv").write_text(textwrap.dedent("""\
                module fv_sva_checker (input logic i_clk, input logic i_rst_n, input logic i_inc,
                                       input logic [3:0] q);
                  // P-OK
                  fv_p_ok: assert property (@(posedge i_clk) (i_rst_n && !i_inc) |=> (q == $past(q) || !i_rst_n));
                  // P-VAC
                  fv_p_vac: assert property (@(posedge i_clk) (i_inc && !i_inc) |=> (q == 4'd9));
                  // C-NEVER
                  fv_c_never: cover property (@(posedge i_clk) (q == 4'd3 && q == 4'd4));
                endmodule
                """))
            h = {"_root": str(root), "_paths": {"build": str(root / "build"), "reports": str(root / "rep")},
                 "files": {"dut": ["rtl/counter.sv"], "sva_checker": "rtl/chk.sv"},
                 "design": {"top": "counter", "clock": {"signal": "i_clk"},
                            "reset": {"signal": "i_rst_n", "active": "low", "cycles": 2},
                            "parameters": {"WIDTH": 4}},
                 "formal": {"depth": 8}, "interface": {"ports": PORTS}}
            cfg = {"name": "q3aformal", "engine": "pdr"}
            ok = q3a.run_property(h, {"id": "P-OK", "mode": "assert"}, cfg, quiet=True)
            self.assertEqual(ok["status"], "PROVEN", ok["error"])
            self.assertEqual(ok["q3aformal"]["profile"], q3a.PROFILE_P0)
            vac = q3a.run_property(h, {"id": "P-VAC", "mode": "assert"}, cfg, quiet=True)
            self.assertEqual(vac["status"], "VACUOUS_PASS", vac["error"])
            cov = q3a.run_property(h, {"id": "C-NEVER", "mode": "cover"}, cfg, quiet=True)
            self.assertEqual(cov["status"], "PROVEN_UNREACHABLE", cov["error"])


class CampaignRegressions(unittest.TestCase):
    """Fixes from the 2026-12 IP campaign (formal-sva + q3aformal vs SymbiYosys)."""

    def test_q3a_vcd_shows_last_frame_in_cycle_table(self) -> None:
        from fv_waveform import _parse_vcd, cycle_table
        window = {"frame_count": 4, "signals": [
            {"name": "__q3a_event_clk", "width": 1, "changes": [[0, "1"]]},
            {"name": "x", "width": 4, "changes": [[0, "0"], [1, "1"], [2, "2"], [3, "3"]]}]}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "t.vcd"
            q3a.write_vcd(path, window, ["clk"])
            table = cycle_table(_parse_vcd(path), ["x"], "clk")
        self.assertEqual(table["rows"][0]["values"], ["0", "1", "2", "3"])

    def test_size_cast_selects_r010_or_event_profile(self) -> None:
        design = {"clocks": [{"signal": "clk"}]}
        version = {"parsed": False}
        dut = "module t; always_ff @(posedge clk) q <= W'(d + 1); endmodule"
        prof, _ = q3a.choose_profile({}, dut, "", design, version)
        self.assertEqual(prof, q3a.PROFILE_P0_R010)
        chk = "a: assert property (@(posedge clk) $stable(d));"
        prof, _ = q3a.choose_profile({}, dut, chk, design, version)
        self.assertEqual(prof, q3a.PROFILE_EVENT)
        prof, _ = q3a.choose_profile({}, "module t; assign y = '{default: 0}; endmodule", "", design, version)
        self.assertEqual(prof, q3a.PROFILE_P0)

    def test_exec_kills_process_group_on_timeout(self) -> None:
        import time
        script = "import subprocess, sys, time; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); time.sleep(30)"
        t0 = time.monotonic()
        res = q3a._exec([sys.executable, "-c", script], Path.cwd(), 1.0)
        self.assertTrue(res["timed_out"])
        self.assertLess(time.monotonic() - t0, 15.0)

    def test_enum_ports_are_connected_through_a_cast(self) -> None:
        # Regression (riscv_v2 csr_file): q3aformal rejects a logic actual on an enum port
        # ("enum input port 'i_csr_op' requires an actual of the same enum type").
        rtl = ("package p;\n  typedef enum logic [1:0] {A = 2'b00, B = 2'b01} e_t;\n"
               "  typedef enum logic {X, Y} unused_t;\nendpackage\n"
               "module dut\n  import p::*;\n (\n  input  logic       clk, // e_t in a comment\n"
               "  input  e_t         op,\n  input  p::e_t      op2,\n  input  logic [1:0] raw,\n"
               "  output e_t         st\n);\n  typedef enum logic {L0, L1} local_t;\n"
               "  assign st = op;\nendmodule\n")
        casts = q3a.enum_port_casts(rtl, "dut")
        self.assertEqual(casts, {"op": "p::e_t", "op2": "p::e_t"})
        self.assertEqual(q3a.enum_port_casts(rtl, "other"), {})
        harness = {"design": {"top": "dut"}, "interface": {"ports": [
            {"name": "clk", "direction": "input", "width": 1},
            {"name": "op", "direction": "input", "width": 2, "dims": ["[1:0]"]},
            {"name": "op2", "direction": "input", "width": 2, "dims": ["[1:0]"]},
            {"name": "raw", "direction": "input", "width": 2, "dims": ["[1:0]"]},
            {"name": "st", "direction": "output", "width": 2, "dims": ["[1:0]"]}]}}
        text = q3a.wrapper_text(harness, ["clk", "op"], casts=casts)
        self.assertIn(".op(p::e_t'(op))", text)
        self.assertIn(".op2(p::e_t'(op2))", text)
        self.assertIn(".raw(raw)", text)
        self.assertIn(".st(st)", text)
        prof, why = q3a.choose_profile({}, "module dut(input logic clk); endmodule", "", {}, {},
                                       wrapper_casts=True)
        self.assertEqual(prof, q3a.PROFILE_P0_R010)
        self.assertTrue(any("enum casts" in w for w in why), why)

    def test_default_memory_budget_is_shared_by_parallel_runs(self) -> None:
        from fv_q3aformal import default_memory_mib
        import os
        ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
        four = default_memory_mib({"parallel_jobs": 4})
        self.assertEqual(four, max(1024, min(8192, int(ram * 0.6 / 4))))
        self.assertLessEqual(4 * four, max(4096, int(ram * 0.6) + 4))
        # an explicit budget applies to each run
        self.assertEqual(default_memory_mib({"memory_mib": 3000, "parallel_jobs": 4}), 3000)

    def test_exec_kills_a_run_above_its_memory_limit(self) -> None:
        # Regression (006 AHB2AXI, issue report P4): q3aformal ignored --memory-mib and
        # filled RAM and swap; the adapter now kills the process group above a hard limit.
        import time
        script = "import time; b = b'x' * (400 << 20); time.sleep(30)"
        t0 = time.monotonic()
        res = q3a._exec([sys.executable, "-c", script], Path.cwd(), 60.0, memory_limit_mib=150)
        self.assertLess(time.monotonic() - t0, 20.0)
        self.assertFalse(res["timed_out"])
        self.assertGreater(res["memory_exceeded_mib"], 150)
        status, _obj, err = q3a.classify(res)
        self.assertEqual(status, "RESOURCE_LIMIT")
        self.assertIn("--memory-mib", err)
        self.assertEqual(q3a.hard_memory_mib(8192), 10752)
        ok = q3a._exec([sys.executable, "-c", "print('{}')"], Path.cwd(), 30.0, memory_limit_mib=150)
        self.assertEqual(ok["returncode"], 0)
        self.assertNotIn("memory_exceeded_mib", ok)

    def test_sby_completed_steps(self) -> None:
        import fv_sby
        log = ("engine_0: ##   0:00:00  Checking assumptions in step 3..\n"
               "engine_0: ##   0:00:01  Checking assertions in step 4..\n")
        self.assertEqual(fv_sby._completed_steps(log), 4)
        self.assertEqual(fv_sby._completed_steps(""), 0)

    def test_evidence_quotes_ignore_markdown_escapes(self) -> None:
        from fv_common import normalize_text
        self.assertEqual(normalize_text(r"GPIO\_CAP\_CTL.EN \[3:0\]"), normalize_text("GPIO_CAP_CTL.EN [3:0]"))

    def test_select_dut_sources_drops_unused_modules_and_included_headers(self) -> None:
        from fv_yosys import select_dut_sources
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "defs.svh").write_text("localparam int A [2] = '{1, 2};\n")
            (d / "top.sv").write_text('`include "defs.svh"\nmodule top; sub u_s(); endmodule\n')
            (d / "sub.sv").write_text("module sub; endmodule\n")
            (d / "other.sv").write_text("module other; endmodule\n")
            (d / "pkg.sv").write_text("package p; endpackage\n")
            paths = [d / n for n in ("defs.svh", "pkg.sv", "top.sv", "sub.sv", "other.sv")]
            kept = [p.name for p in select_dut_sources(paths, "top")]
        self.assertEqual(kept, ["pkg.sv", "top.sv", "sub.sv"])

    def test_both_edge_clock_keeps_posedge_reset_model(self) -> None:
        # 012 phy: init lists i_clk_core and i_clk_core@negedge; the later negedge entry
        # used to overwrite the edge of every reset helper on i_clk_core (q3a RTL-024).
        clocks = [{"name": "clk", "signal": "clk", "edge": "posedge"},
                  {"name": "clk@negedge", "signal": "clk", "edge": "negedge"},
                  {"name": "nclk", "signal": "nclk", "edge": "negedge"}]
        self.assertEqual(q3a.clock_edges(clocks), {"clk": "posedge", "nclk": "negedge"})
        self.assertEqual(q3a.clock_edges(list(reversed(clocks)))["clk"], "posedge")
        harness = {"interface": {"ports": [{"name": n, "direction": "input"} for n in ("clk", "nclk", "rst_n")]},
                   "design": {"clocks": clocks, "resets": [{"name": "rst_n", "signal": "rst_n", "active": "low",
                                                            "clock": "clk", "cycles": 2}]}}
        spec = q3a.reset_specs(harness, {})[0]
        self.assertEqual((spec["clock"], spec["edge"]), ("clk", "posedge"))
        target = {"inner": "@(posedge clk) disable iff (!rst_n) 1'b1", "label": "fv_p", "role": "assert"}
        for guard in (False, True):
            out = q3a.build_helpers(target, [spec], 2, 4, harness["design"], "monotonic", pulse_guard=guard)
            text = "\n".join(list(out["helpers"].values()) + out["aux"] + list(out["toggles"].values()))
            self.assertNotIn("negedge clk", text)
            self.assertIn("posedge clk", text)

    def test_multiclock_sby_checks_sample_on_property_edge(self) -> None:
        # 012 PRP-MEM009-01: under multiclock on, a combinational check also judged the
        # half cycle between the rising edge and a same-clock falling-edge flop update.
        import shutil
        import subprocess
        import fv_render
        import fv_sby
        block = fv_render._check_block("clk", "posedge")
        self.assertEqual(block[0], "`ifdef FV_MULTICLOCK")
        self.assertIn("  always @(posedge clk) begin", block)
        self.assertIn("  always @* begin", block)
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "a.sv"
            f.write_text("module a; endmodule\n")
            self.assertIn("-DFV_MULTICLOCK", fv_sby._read_command({}, [f], True))
            self.assertNotIn("-DFV_MULTICLOCK", fv_sby._read_command({}, [f], False))
            if not shutil.which("sby"):
                self.skipTest("sby not installed")
            body = "\n".join(block + ["    if (!init && rst_n) assert(r_f {op} r_r);", "  end"])
            src = ("module m (input logic clk, input logic rst_n, input logic d);\n"
                   "  logic r_r, r_f;\n"
                   "  always_ff @(posedge clk or negedge rst_n) if (!rst_n) r_r <= 1'b0; else r_r <= d;\n"
                   "  always_ff @(negedge clk or negedge rst_n) if (!rst_n) r_f <= 1'b0; else r_f <= r_r;\n"
                   "  reg init = 1'b1;\n  always @(posedge clk) init <= 1'b0;\n"
                   "  always @(*) if (init) assume(!rst_n); else assume(rst_n);\n"
                   "{body}\nendmodule\n")
            for name, op, want in (("holds", "==", "PASS"), ("broken", "!=", "FAIL")):
                (Path(tmp) / f"{name}.sv").write_text(src.format(body=body.format(op=op)))
                (Path(tmp) / f"{name}.sby").write_text(
                    "[options]\nmode bmc\ndepth 8\nmulticlock on\n[engines]\nsmtbmc\n[script]\n"
                    f"read_verilog -formal -sv -DFV_MULTICLOCK {name}.sv\nprep -top m\n[files]\n{name}.sv\n")
                out = subprocess.run(["sby", "-f", f"{name}.sby"], cwd=tmp, capture_output=True,
                                     text=True, timeout=120).stdout
                self.assertIn(f"DONE ({want}", out, name)


if __name__ == "__main__":
    unittest.main()


class BoundedPassActivationTests(unittest.TestCase):
    """A BMC_PASS counts only if the reached bound is past reset and contains a trigger."""

    def _run(self, act_status: str, clocks: int = 1, n_cycles: int = 2, window: int = 0):
        import fv_q3aformal as q
        r = object.__new__(q._Run)
        r.design = {"clocks": [{"signal": f"clk{i}"} for i in range(clocks)]} if clocks > 1 \
            else {"clock": {"signal": "clk"}}
        r.prop = {"id": "P", "window": window}
        r.n_cycles = n_cycles
        r.helpers = {"items": {"fv_q3a_act": "..."}, "antecedent": "req"}
        r.remaining = lambda: 100.0
        r.frames_asked: list[int] = []

        def phase(*_a, **k):
            r.frames_asked.append(k.get("frames"))
            return {"status": act_status}
        r.phase = phase
        return r

    def test_trigger_must_leave_room_for_the_whole_attempt(self) -> None:
        # A response with max_delay 3: the trigger is searched 3 steps before the bound.
        res = {"status": "BMC_PASS"}
        r = self._run("COVERED", window=3)
        r.activation_within_bound(res, 10)
        self.assertEqual(r.frames_asked, [7])
        self.assertEqual(res["status"], "BMC_PASS")
        # No room left after the reset prefix: nothing was checked to its end.
        res = {"status": "BMC_PASS"}
        r = self._run("COVERED", window=7)
        r.activation_within_bound(res, 10)
        self.assertEqual(r.frames_asked, [])
        self.assertEqual(res["status"], "VACUOUS_PASS")
        self.assertIn("at least 7 cycle", res["vacuity_detail"]["reason"])

    def test_trigger_beyond_reached_bound_is_vacuous(self) -> None:
        res = {"status": "BMC_PASS"}
        self._run("BOUNDED_COVER_MISS").activation_within_bound(res, 10)
        self.assertEqual(res["status"], "VACUOUS_PASS")
        self.assertEqual(res["effective_depth"], 10)

    def test_trigger_within_bound_keeps_bmc_pass(self) -> None:
        res = {"status": "BMC_PASS"}
        self._run("COVERED").activation_within_bound(res, 10)
        self.assertEqual(res["status"], "BMC_PASS")

    def test_bound_inside_reset_prefix_is_not_a_pass(self) -> None:
        res = {"status": "BMC_PASS"}
        self._run("COVERED", clocks=2).activation_within_bound(res, 3)
        self.assertEqual(res["status"], "TIMEOUT")
        self.assertIn("reset prefix", res["error"])
