"""Targets without a clock of their own: checked inside their clocked parent (fv_context)."""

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

import fv_context as C  # noqa: E402
from fv_common import load_manifest  # noqa: E402

HAS_Q3A = shutil.which("q3aformal") is not None or shutil.which("q3aformal-sourcecheck") is not None

NESTED = """\
module comb(input logic [3:0] a, input logic [3:0] b, output logic [3:0] y, output logic z);
  assign y = a & b;
  assign z = |a;
endmodule
module mid(input logic [3:0] p, input logic [3:0] q, output logic [3:0] r);
  // a comment naming u_c (p) must not confuse the search
  comb u_c(.a(p), .b(q), .y(r), .z());
endmodule
module par #(parameter int W = 4, parameter bit EN = 1)(input logic clk, input logic rst_n,
                                                        input logic [3:0] x, output logic [3:0] q);
  logic [3:0] r1, r2;
  always_ff @(posedge clk or negedge rst_n)
    if (!rst_n) begin r1 <= '0; r2 <= '0; end
    else begin r1 <= x; r2 <= ~x; end
  if (EN) begin : g_on
    mid u_m(.p(r1), .q(r2), .r(q));
  end else begin : g_off
    assign q = '0;
  end
endmodule
"""

TWO_CLOCKS = """\
module inv(input logic [3:0] a, output logic [3:0] y);
  assign y = ~a;
endmodule
module mix(input logic [3:0] a, input logic [3:0] b, output logic [3:0] y);
  assign y = a ^ b;
endmodule
module par2(input logic clk_a, input logic rst_a_n, input logic clk_b, input logic rst_b_n,
            input logic [3:0] x, output logic [3:0] qa, output logic [3:0] qb, output logic [3:0] qc);
  logic [3:0] ra, rb, sb, sc, y_b, y_c;
  always_ff @(posedge clk_a or negedge rst_a_n)
    if (!rst_a_n) begin ra <= '0; sc <= '0; end
    else begin ra <= x; sc <= y_c; end
  always_ff @(posedge clk_b or negedge rst_b_n)
    if (!rst_b_n) begin rb <= '0; sb <= '0; end
    else begin rb <= x; sb <= y_b; end
  inv u_c(.a(rb), .y(y_b));
  mix u_x(.a(ra), .b(rb), .y(y_c));
  assign qa = ra;
  assign qb = sb;
  assign qc = sc;
endmodule
"""


def _manifest(tmp: Path, text: str, top: str, extra: dict | None = None) -> dict:
    (tmp / "src").mkdir(parents=True, exist_ok=True)
    (tmp / "src" / "d.sv").write_text(text)
    (tmp / "formal").mkdir(exist_ok=True)
    doc = {"schema_version": "1.0", "name": top, "top": top,
           "rtl": {"sources": [str(tmp / "src" / "d.sv")]}, **(extra or {})}
    (tmp / "formal" / "design.json").write_text(json.dumps(doc))
    return load_manifest(tmp / "formal" / "design.json")


class SourceEditTests(unittest.TestCase):
    """Copying the parent: header, instance statement and probes (no tools needed)."""

    def _edit(self, text: str, module: str, link: dict, child_is_target: bool = True,
              probes: list | None = None) -> str:
        clean = C.blank(text)
        pos = C.find_module(clean, module)
        self.assertIsNotNone(pos)
        probes = probes or [{"name": "a", "width": 4, "expr": "r1"},
                            {"name": "y", "width": 4, "expr": "w_y"},
                            {"name": "z", "width": 1, "expr": ""}]
        return C._edit_module(text, clean, pos, f"{module}__fv_t", probes, link, "t", child_is_target)

    def test_ansi_header_with_import_and_parameters(self) -> None:
        text = ("module p\n  import pkg::*;\n#(parameter int W = 4)(\n  input logic clk,\n"
                "  input logic [3:0] x /* (x) */\n);\n  logic [3:0] r1, w_y;\n"
                "  c #(.N(2)) u_c (.a(r1), .y(w_y), .z());\nendmodule\n")
        out = self._edit(text, "p", {"module": "c", "local": "u_c"})
        self.assertIn("module p__fv_t", out)
        self.assertIn("import pkg::*;", out)
        self.assertIn("output logic [3:0] fv_probe_a", out)
        self.assertIn("output logic fv_probe_z", out)
        self.assertIn("assign fv_probe_a = r1;", out)
        self.assertIn(".z(fv_probe_z)", out)                  # unconnected output tapped
        self.assertNotIn("assign fv_probe_z", out)
        # the probes go after the instance statement, inside the module
        self.assertLess(out.index("u_c ("), out.index("assign fv_probe_a"))
        self.assertLess(out.index("assign fv_probe_y"), out.index("endmodule"))

    def test_non_ansi_header(self) -> None:
        text = ("module p (clk, x, q);\n  input clk;\n  input [3:0] x;\n  output [3:0] q;\n"
                "  wire [3:0] r1, w_y;\n  c u_c (.a(r1), .y(w_y), .z());\nendmodule\n")
        out = self._edit(text, "p", {"module": "c", "local": "u_c"})
        self.assertIn("module p__fv_t (clk, x, q, fv_probe_a, fv_probe_y, fv_probe_z);", out)
        self.assertIn("output logic [3:0] fv_probe_a;", out)

    def test_intermediate_level_retypes_the_instance_and_passes_the_probes_up(self) -> None:
        out = self._edit(NESTED, "par", {"module": "mid", "local": "g_on.u_m"}, child_is_target=False)
        self.assertIn("mid__fv_t u_m(.p(r1), .q(r2), .r(q), .fv_probe_a(fv_probe_a)", out)
        self.assertNotIn("assign fv_probe", out)

    def test_generate_branches_with_the_same_instance_name(self) -> None:
        text = ("module p(input logic clk, output logic [3:0] q);\n  logic [3:0] r1, w_y;\n"
                "  if (1) begin : g_a\n    c u_c (.a(r1), .y(w_y), .z());\n  end else begin : g_b\n"
                "    c u_c (.a(4'd0), .y(w_y), .z());\n  end\nendmodule\n")
        out = self._edit(text, "p", {"module": "c", "local": "g_b.u_c"})
        lines = out.splitlines()
        at = next(i for i, ln in enumerate(lines) if "assign fv_probe_a" in ln)
        self.assertIn("begin : g_b", "\n".join(lines[:at]))
        self.assertIn("c u_c (.a(4'd0)", lines[at])           # the g_b instance, not g_a's

    def test_positional_connections_are_refused_for_a_probe_path(self) -> None:
        text = "module p(input logic clk);\n  logic [3:0] a, y;\n  m u_m (a, y);\nendmodule\n"
        with self.assertRaises(C.ContextError):
            self._edit(text, "p", {"module": "m", "local": "u_m"}, child_is_target=False)

    def test_generate_loop_instances_are_refused(self) -> None:
        with self.assertRaises(C.ContextError):
            C.find_instance("x", 0, 1, "c", "g[0].u_c")

    def test_the_copy_keeps_the_line_numbers_of_the_original(self) -> None:
        for text, link, leaf in ((NESTED, {"module": "mid", "local": "g_on.u_m"}, False),
                                 ("module p (clk, x);\n  input clk;\n  input [3:0] x;\n  wire [3:0] r1, w_y;\n"
                                  "  c u_c (.a(r1), // a\n        .y(w_y));\nendmodule\n",
                                  {"module": "c", "local": "u_c"}, True)):
            module = "par" if link["module"] == "mid" else "p"
            clean = C.blank(text)
            pos = C.find_module(clean, module)
            out = self._edit(text, module, link, child_is_target=leaf)
            self.assertEqual(out.count("\n"), text[pos["start"]:pos["end_after"]].count("\n"))

    def test_tool_messages_point_at_the_original_source(self) -> None:
        lmap = [{"start": 10, "end": 20, "file": "/rtl/p.sv", "orig_start": 5}]
        msg = "E ctx/fv_ctx_t.sv:12:3: bad; ctx/fv_ctx_t.sv:40: harness"
        self.assertEqual(C.map_lines(msg, "ctx/fv_ctx_t.sv", lmap),
                         "E /rtl/p.sv:7:3 (context copy ctx/fv_ctx_t.sv:12): bad; ctx/fv_ctx_t.sv:40: harness")

    def test_bind_line_uses_hierarchical_references(self) -> None:
        ctx = {"context_module": "par", "relative_instance": "g_on.u_m.u_c",
               "inputs": [{"name": "clk", "harness": "clk"}, {"name": "a", "harness": "ctx_a"}],
               "ports": [{"name": "a"}, {"name": "y"}]}
        line = C.bind_line(ctx, ["clk", "ctx_a", "a", "y"])
        self.assertEqual(line, "bind par fv_sva_checker fv_bind (.clk(clk), .ctx_a(a), "
                               ".a(g_on.u_m.u_c.a), .y(g_on.u_m.u_c.y));")


class ClockChoiceTests(unittest.TestCase):
    """The corresponding clock: decided from the registers tied to the module."""

    VIEW = {"clocks": [{"signal": "clk_a", "edge": "posedge", "flops": 3,
                        "resets": [{"signal": "rst_a_n", "kind": "async", "active": "low", "flops": 3}]},
                       {"signal": "clk_b", "edge": "posedge", "flops": 2,
                        "resets": [{"signal": "rst_b", "kind": "sync", "active": "high", "flops": 2}]}],
            "related": [{"signal": "clk_b", "edge": "posedge", "flops": 2,
                         "resets": [{"signal": "rst_b", "kind": "sync", "active": "high", "flops": 2}]}]}
    INPUTS = {"clk_a", "clk_b", "rst_a_n", "rst_b", "x"}

    def test_the_clock_of_the_connected_registers_wins(self) -> None:
        c = C._pick_clock({}, self.VIEW, "par", self.INPUTS, "m (u_m)")
        self.assertEqual((c["signal"], c["edge"]), ("clk_b", "posedge"))
        r = C._pick_reset({}, c, self.VIEW, "par", self.INPUTS, {})
        self.assertEqual(r, {"signal": "rst_b", "active": "high", "kind": "sync", "cycles": 2})

    def test_two_connected_clocks_need_a_choice(self) -> None:
        view = {**self.VIEW, "related": self.VIEW["clocks"]}
        with self.assertRaises(C.ContextError) as cm:
            C._pick_clock({}, view, "par", self.INPUTS, "m (u_m)")
        self.assertIn("clk_a", str(cm.exception))
        self.assertIn("clk_b", str(cm.exception))
        c = C._pick_clock({"clock": {"signal": "clk_a"}}, view, "par", self.INPUTS, "m (u_m)")
        self.assertEqual(c["signal"], "clk_a")
        self.assertEqual(C._pick_reset({}, c, view, "par", self.INPUTS, {})["signal"], "rst_a_n")

    def test_a_named_clock_must_be_a_port_of_the_parent(self) -> None:
        with self.assertRaises(C.ContextError):
            C._pick_clock({"clock": {"signal": "clk_x"}}, self.VIEW, "par", self.INPUTS, "m")

    def test_no_connected_register_falls_back_to_the_only_clock(self) -> None:
        view = {"clocks": self.VIEW["clocks"][:1], "related": []}
        self.assertEqual(C._pick_clock({}, view, "par", self.INPUTS, "m")["signal"], "clk_a")
        with self.assertRaises(C.ContextError):
            C._pick_clock({}, {"clocks": self.VIEW["clocks"], "related": []}, "par", self.INPUTS, "m")

    def test_classification(self) -> None:
        self.assertTrue(C.is_context_target({"id": "t", "module": "m"}))
        self.assertTrue(C.is_context_target({"id": "t", "module": "m", "context": {},
                                             "clock": {"signal": "clk"}}))
        self.assertFalse(C.is_context_target({"id": "t", "module": "m", "clock": {"signal": "c"},
                                              "reset": {"signal": "r"}}))
        self.assertFalse(C.is_context_target({"id": "t", "module": "m", "clock": {"signal": "c"}}))


@unittest.skipUnless(HAS_Q3A, "q3aformal is not installed")
class ResolveTests(unittest.TestCase):
    def test_nearest_clocked_ancestor_through_a_combinational_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            man = _manifest(Path(tmp), NESTED, "par")
            ctx = C.prepare(man, {"id": "cmb", "module": "comb"}, Path(tmp) / "ctx")
            self.assertEqual(ctx["context_module"], "par")          # mid has no register
            self.assertEqual(ctx["instance"], "g_on.u_m.u_c")
            self.assertEqual(ctx["clock"]["signal"], "clk")
            self.assertEqual((ctx["reset"]["signal"], ctx["reset"]["kind"], ctx["reset"]["active"]),
                             ("rst_n", "async", "low"))
            self.assertEqual([c["module"] for c in ctx["chain"]], ["mid", "comb"])
            text = Path(ctx["harness_file"]).read_text()
            self.assertIn("module par__fv_cmb", text)
            self.assertIn("module mid__fv_cmb", text)
            self.assertIn("module fv_ctx_cmb", text)
            self.assertIn(".z(fv_probe_z)", text)
            # the user's RTL is untouched
            self.assertEqual((Path(tmp) / "src" / "d.sv").read_text(), NESTED)
            # line N of a copied module is line N of the original
            gen = text.splitlines()
            at = next(i for i, ln in enumerate(gen) if "always_ff" in ln) + 1
            mapped = C.map_lines(f"x.sv:{at}: msg", "x.sv", ctx["line_map"])
            want = next(i for i, ln in enumerate(NESTED.splitlines()) if "always_ff" in ln) + 1
            self.assertRegex(mapped, rf"^\S*/src/d\.sv:{want} \(context copy x\.sv:{at}\)")

    def test_the_clock_of_the_registers_around_the_module(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            man = _manifest(Path(tmp), TWO_CLOCKS, "par2")
            ctx = C.resolve(man, {"id": "i", "module": "inv"})
            self.assertEqual(ctx["clock"]["signal"], "clk_b")
            self.assertEqual(ctx["reset"]["signal"], "rst_b_n")
            self.assertEqual([c["signal"] for c in ctx["clocks"]], ["clk_b", "clk_a"])
            self.assertEqual({r["signal"]: r["clock"] for r in ctx["resets"]},
                             {"rst_b_n": "clk_b", "rst_a_n": "clk_a"})
            with self.assertRaises(C.ContextError) as cm:
                C.resolve(man, {"id": "m", "module": "mix"})
            self.assertIn("2 clocks", str(cm.exception))
            ctx = C.resolve(man, {"id": "m", "module": "mix", "context": {}, "clock": {"signal": "clk_a"}})
            self.assertEqual((ctx["clock"]["signal"], ctx["reset"]["signal"]), ("clk_a", "rst_a_n"))

    def test_errors_name_what_to_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            man = _manifest(Path(tmp), NESTED, "par")
            with self.assertRaises(C.ContextError) as cm:
                C.resolve(man, {"id": "p", "module": "par"})
            self.assertIn("design top", str(cm.exception))
            with self.assertRaises(C.ContextError) as cm:
                C.resolve(man, {"id": "c", "module": "comb", "context": {"module": "nope"}})
            self.assertIn("mid, par", str(cm.exception))


SPEC = """\
# PAR

## Requirements

| ID | Text |
|---|---|
| REQ-C-001 | The combiner output `y` shall be the bitwise AND of `a` and `b`. |
| REQ-C-002 | In the block, `y` shall be zero because `b` is the complement of `a`. |
| REQ-C-003 | The combiner input `a` shall reach the value 5. |
"""


def _item(iid: str, line: int, quote: str, props: list) -> dict:
    return {"id": iid, "kind": "requirement", "spec_ids": [iid], "feature": "F1", "source": f"L{line}",
            "quote": quote, "statement": quote, "verdict": "formalizable", "reason_class": "behavioral",
            "reason": "the signals are ports of the combiner", "target": "cmb", "properties": props}


@unittest.skipUnless(HAS_Q3A, "q3aformal is not installed")
class FlowTests(unittest.TestCase):
    def _cli(self, *args: str) -> tuple[int, str]:
        e = os.environ.copy()
        e.pop("FV_ALLOW_MISSING_SVA_APPROVAL", None)
        p = subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(SKILL),
                           capture_output=True, text=True, env=e)
        return p.returncode, p.stdout + p.stderr

    def _project(self, tmp: Path, target: dict, items: list) -> Path:
        (tmp / "src").mkdir()
        (tmp / "spec").mkdir()
        (tmp / "src" / "d.sv").write_text(NESTED)
        (tmp / "spec" / "spec.md").write_text(SPEC)
        rc, out = self._cli("init", "--project", str(tmp), "--top", "par", "--spec", str(tmp / "spec" / "spec.md"),
                            "--rtl", str(tmp / "src" / "d.sv"))
        self.assertEqual(rc, 0, out)
        doc = {"schema_version": "2.0", "design": {"name": "par", "top": "par", "spec": "spec/spec.md"},
               "targets": [target], "items": items}
        (tmp / "formal" / "spec" / "spec_analysis.json").write_text(json.dumps(doc, indent=1))
        return tmp / "formal" / "design.json"

    def test_combinational_target_runs_on_the_parent_clock(self) -> None:
        lines = SPEC.splitlines()
        items = [
            _item("REQ-C-001", 7, lines[6].split("| ")[2].rstrip(" |"),
                  [{"id": "PRP-C-001", "kind": "always", "role": "assert", "title": "y is a AND b",
                    "expr": "y == (a & b)"}]),
            _item("REQ-C-002", 8, lines[7].split("| ")[2].rstrip(" |"),
                  [{"id": "PRP-C-002", "kind": "always", "role": "assert", "title": "y is zero in par",
                    "expr": "y == 4'd0"},
                   {"id": "PRP-C-003", "kind": "always", "role": "assert", "title": "a stays zero (false)",
                    "expr": "a == 4'd0"}]),
            _item("REQ-C-003", 9, lines[8].split("| ")[2].rstrip(" |"),
                  [{"id": "COV-C-003", "kind": "cover", "role": "cover", "title": "a reaches 5",
                    "expr": "a == 4'd5"}]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            design = self._project(Path(tmp), {"id": "cmb", "module": "comb", "depth": 8,
                                               "description": "the combiner, inside its clocked parent"},
                                   items)
            rc, out = self._cli("analyze", "--design", str(design), "--run", "--backend", "q3aformal")
            self.assertEqual(rc, 0, out)
            tdir = Path(tmp) / "formal" / "targets" / "cmb" / "formal"
            res = json.loads((tdir / "results" / "formal_results.json").read_text())
            status = {p["id"]: p["status"] for p in res["properties"]}
            self.assertEqual(status["PRP-C-001"], "PROVEN")
            self.assertEqual(status["PRP-C-002"], "PROVEN")     # true only with par's registers
            self.assertEqual(status["PRP-C-003"], "FAIL")
            self.assertEqual(status["COV-C-003"], "COVERED")
            tdesign = json.loads((tdir / "design.json").read_text())
            self.assertEqual(tdesign["top"], "fv_ctx_cmb")
            self.assertEqual(tdesign["clock"]["signal"], "clk")
            sva = (tdir / "src" / "generated" / "fv_sva_checker.sv").read_text()
            self.assertIn("@(posedge clk) disable iff (!rst_n)", sva)
            self.assertIn("bind par fv_sva_checker fv_bind (", sva)
            self.assertIn(".y(g_on.u_m.u_c.y)", sva)
            summary = (Path(tmp) / "formal" / "reports" / "summary.md").read_text()
            self.assertIn("`comb` in `par` (`g_on.u_m.u_c`), clock `clk`, reset `rst_n`", summary)

    def test_validation_of_context_targets(self) -> None:
        item = _item("REQ-C-001", 7, SPEC.splitlines()[6].split("| ")[2].rstrip(" |"),
                     [{"id": "PRP-C-001", "kind": "always", "role": "assert", "title": "y is a AND b",
                       "expr": "y == (a & b)"}])
        with tempfile.TemporaryDirectory() as tmp:
            design = self._project(Path(tmp), {"id": "cmb", "module": "comb", "clock": {"signal": "clk"},
                                               "description": "half-declared"}, [item])
            rc, out = self._cli("analyze", "--design", str(design))
            self.assertNotEqual(rc, 0)
            self.assertIn("omit both, or add `context`", out)
            doc = json.loads((Path(tmp) / "formal" / "spec" / "spec_analysis.json").read_text())
            doc["targets"][0] = {"id": "cmb", "module": "comb", "parameters": {"W": 4},
                                 "context": {"module": "par", "path": "x"}, "description": "bad"}
            (Path(tmp) / "formal" / "spec" / "spec_analysis.json").write_text(json.dumps(doc))
            rc, out = self._cli("analyze", "--design", str(design))
            self.assertNotEqual(rc, 0)
            self.assertIn("TARGET_CONTEXT", out)
            self.assertIn("unknown context key(s) path", out)
            self.assertIn("remove `parameters`", out)


if __name__ == "__main__":
    unittest.main()
