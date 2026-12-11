"""Spec-analysis flow: inventory, validation, per-target build, reports, approval, run."""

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

from fv_analysis import inventory, validate  # noqa: E402
from fv_common import load_manifest  # noqa: E402

COUNTER = SKILL / "examples" / "counter"
HAS_YOSYS = shutil.which("yosys") is not None


def _cli(*args: str, env: dict | None = None) -> tuple[int, str, str]:
    e = os.environ.copy()
    e.pop("FV_ALLOW_MISSING_SVA_APPROVAL", None)
    if env:
        e.update(env)
    p = subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(SKILL),
                       capture_output=True, text=True, env=e)
    return p.returncode, p.stdout, p.stderr


def _project(tmp: Path) -> Path:
    project = tmp / "counter"
    shutil.copytree(COUNTER / "spec", project / "spec")
    shutil.copytree(COUNTER / "src", project / "src")
    rc, out, err = _cli("init", "--project", str(project), "--top", "counter",
                        "--spec", str(project / "spec" / "spec.md"),
                        "--rtl", str(project / "src" / "rtl" / "filelist.f"))
    assert rc == 0, out + err
    d = json.loads((project / "formal" / "design.json").read_text())
    d.setdefault("formal", {})["backend"] = "yosys"
    d["formal"]["depth"] = 20
    (project / "formal" / "design.json").write_text(json.dumps(d, indent=2))
    return project


def _analysis(project: Path) -> dict:
    spec = (project / "spec" / "spec.md").read_text().splitlines()
    clk = {"signal": "i_clk", "edge": "posedge"}
    rst = {"signal": "i_rst_n", "active": "low", "kind": "async", "cycles": 2}
    return {
        "schema_version": "2.0",
        "design": {"name": "counter", "top": "counter", "spec": "spec/spec.md"},
        "targets": [{"id": "counter", "module": "counter", "clock": clk, "reset": rst,
                     "parameters": {"WIDTH": 4}, "depth": 20,
                     "models": [{"name": "m_q", "width": 4, "reset_value": "0",
                                 "next": "i_inc ? m_q + 4'd1 : m_q",
                                 "description": "spec count: +1 per enabled edge, wrapping"}],
                     "description": "the whole counter"}],
        "items": [
            {"id": "SP-RST", "kind": "statement", "spec_ids": [], "feature": "F01",
             "source": "L37", "quote": "While `i_rst_n` is low, `q` shall be `4'b0000`.",
             "statement": "reset value", "verdict": "formalizable", "reason_class": "behavioral",
             "reason": "q is a port and its reset value is stated.", "target": "counter",
             "properties": [{"id": "PRP-RST-01", "kind": "reset_value", "role": "assert",
                             "title": "q is zero in reset", "expr": "q == 4'd0"}]},
            {"id": "SP-INC", "kind": "statement", "spec_ids": [], "feature": "F02",
             "source": "L44-L48", "quote": spec[43].strip(), "statement": "count and wrap",
             "verdict": "formalizable", "reason_class": "behavioral",
             "reason": "q follows the spec counting model, including the wrap.", "target": "counter",
             "properties": [{"id": "PRP-INC-01", "kind": "always", "role": "assert",
                             "title": "q equals the spec count model", "expr": "q == m_q"},
                            {"id": "COV-INC-01", "kind": "cover", "role": "cover",
                             "title": "the wrap is reachable", "expr": "i_inc && q == 4'd15"}]},
            {"id": "SP-WIDTH", "kind": "statement", "spec_ids": [], "feature": "F01",
             "source": "L56", "quote": "The counter output `q` shall be `WIDTH` bits wide.",
             "statement": "width", "verdict": "not_formalizable", "reason_class": "structural",
             "reason": "port width is an elaboration fact, checked by the interface."},
            {"id": "F02", "kind": "feature", "spec_ids": [], "feature": "F02", "source": "L14",
             "quote": "Increment enable with wrap from the maximum value to zero",
             "statement": "counting", "verdict": "formalizable", "reason_class": "behavioral",
             "reason": "checked through the counting model properties.", "covered_by": ["PRP-INC-01"]},
        ],
    }


class InventoryTests(unittest.TestCase):
    def test_defined_ids_invariants_and_normative_lines(self) -> None:
        spec = "\n".join([
            "# Spec", "## Requirements", "| ID | Text |", "|---|---|",
            "| REQ-A-001 | The block shall count. |", "| FEAT-002 | Counting |",
            "## 5.4 Invariants", "- Occupancy never exceeds four.",
            "## Text", "The output shall be low after reset.", "A plain sentence.",
        ])
        inv = {p["id"]: p for p in inventory(spec)}
        self.assertEqual(inv["REQ-A-001"]["class"], "defined")
        self.assertEqual(inv["FEAT-002"]["kind"], "feature")
        self.assertIn("INV-L8", inv)
        self.assertIn("NS-L10", inv)
        self.assertNotIn("NS-L11", inv)


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class AnalysisFlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.project = _project(Path(self.tmp.name))
        self.design = str(self.project / "formal" / "design.json")
        self.apath = self.project / "formal" / "spec" / "spec_analysis.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_init_writes_scaffold_and_inventory(self) -> None:
        self.assertTrue(self.apath.is_file())
        self.assertTrue((self.project / "formal" / "spec" / "spec_points.md").is_file())
        self.assertFalse((self.project / "formal" / "spec" / "requirements.md").exists())
        mods = json.loads((self.project / "formal" / "spec" / "rtl_modules.json").read_text())
        self.assertEqual(mods["modules"][0]["module"], "counter")

    def test_backend_rejection_names_the_initial_block(self) -> None:
        # q3aformal's event-mask profile rejects an `initial` parameter check with a message
        # about generate constructs; the warning quotes the RTL line it points at.
        from fv_analysis import frontend_backend_blocker
        manifest = load_manifest(self.design)
        rtl = next(Path(p) for p in __import__("fv_common").source_files(manifest)["sources"])
        lines = rtl.read_text().splitlines()
        lines.insert(1, "  initial begin if (1 != 1) $fatal(1, \"bad\"); end")
        rtl.write_text("\n".join(lines) + "\n")
        reports = Path(manifest["_paths"]["reports"])
        reports.mkdir(parents=True, exist_ok=True)
        (reports / "cdc.json").write_text(json.dumps({"frontend": {"cross_check": {
            "status": "SKIPPED",
            "reason": "Q3AFORMAL could not lower the design with the event-mask profile: Q3A_EVENT_ERROR "
                      f"src/{rtl.name}:2:3: T016 hierarchy slice rejects generated declarations"}}}))
        msg = frontend_backend_blocker(manifest)
        self.assertIn("the source there is `initial begin", msg)
        self.assertIn("generate `if (cond)", msg)

    def test_a_stale_cdc_report_is_rebuilt_before_its_warning_is_used(self) -> None:
        # Regression (S-022-6; riscv_v2 re-check on a new q3aformal build): a kept cdc.json
        # carried an older frontend's verdict (here a clock-schedule mismatch, which C1 caused
        # and 30c83ebb no longer has) into every later analyze.
        from unittest import mock
        import fv_domains
        from fv_analysis import frontend_backend_blocker, refresh_cdc
        manifest = load_manifest(self.design)
        reports = Path(manifest["_paths"]["reports"])
        reports.mkdir(parents=True, exist_ok=True)
        cdc = reports / "cdc.json"
        cdc.write_text(json.dumps({"inputs_sha256": "from-an-older-build", "frontend": {"cross_check": {
            "status": "DISAGREES", "mismatches": ["q: dataflow clock i_clk, Q3AFORMAL clock w_clk"]}}}))
        self.assertIn("event schedule", frontend_backend_blocker(manifest))
        refresh_cdc(manifest)
        doc = json.loads(cdc.read_text())
        self.assertEqual(doc.get("inputs_sha256"), fv_domains.inputs_fingerprint(manifest))
        self.assertEqual(frontend_backend_blocker(manifest), "")
        stamp = cdc.stat().st_mtime_ns
        refresh_cdc(manifest)                                   # up to date: left alone
        self.assertEqual(cdc.stat().st_mtime_ns, stamp)
        with mock.patch("fv_tools.backend_version", return_value="another frontend build"):
            self.assertTrue(fv_domains.cdc_is_stale(manifest, cdc))
        rtl = next(Path(p) for p in __import__("fv_common").source_files(manifest)["sources"])
        rtl.write_text(rtl.read_text() + "\n// edited\n")
        self.assertTrue(fv_domains.cdc_is_stale(manifest, cdc))

    def test_validation_errors(self) -> None:
        doc = _analysis(self.project)
        doc["items"][0]["quote"] = "While reset is low q is zero"   # not verbatim
        doc["items"][2]["verdict"] = "partially_formalizable"       # partial without properties/missing
        doc["items"][2]["reason_class"] = "ambiguous"
        doc["items"][3]["covered_by"] = ["PRP-NOPE"]
        res, _ = validate(load_manifest(self.design), doc)
        codes = {e["code"] for e in res.errors}
        self.assertIn("QUOTE", codes)
        self.assertIn("MISSING", codes)
        self.assertIn("PROPERTIES", codes)
        self.assertIn("COVERED_BY", codes)

    def test_not_formalizable_with_covered_by_names_the_field(self) -> None:
        # Regression (017 QSPI, S-017-1): the error used to say "must not carry properties".
        doc = _analysis(self.project)
        doc["items"][2]["covered_by"] = ["PRP-INC-01"]
        res, _ = validate(load_manifest(self.design), doc)
        msgs = [e["message"] for e in res.errors if e["code"] == "PROPERTIES"]
        self.assertTrue(msgs, res.errors)
        self.assertIn("covered_by", msgs[0])
        self.assertNotIn("carry properties", msgs[0])

    def test_item_without_kind_reports_the_error_instead_of_crashing(self) -> None:
        # Regression (015 Timer, S-015_Timer-1): reports sorted by kind raised TypeError on None.
        doc = _analysis(self.project)
        del doc["items"][0]["kind"]
        self.apath.write_text(json.dumps(doc, indent=2))
        rc, out, err = _cli("analyze", "--design", self.design)
        self.assertNotIn("Traceback", err)
        self.assertIn("ITEM_KIND", out + err)
        self.assertNotEqual(rc, 0)

    def test_inventory_error_for_unanalyzed_defined_point(self) -> None:
        spec = self.project / "spec" / "spec.md"
        spec.write_text(spec.read_text() + "\n| REQ-X-001 | The counter shall never skip. |\n")
        res, _ = validate(load_manifest(self.design), _analysis(self.project))
        self.assertIn("INVENTORY", {e["code"] for e in res.errors})

    def test_analyze_builds_target_reports_and_runs(self) -> None:
        self.apath.write_text(json.dumps(_analysis(self.project), indent=2))
        rc, out, err = _cli("analyze", "--design", self.design, "--run", "--backend", "yosys")
        self.assertEqual(rc, 0, out + err)
        rep = self.project / "formal" / "reports"
        f = json.loads((rep / "formalizability.json").read_text())
        self.assertEqual(f["summary"]["by_verdict"], {"formalizable": 3, "not_formalizable": 1})
        rows = {r["id"]: r for r in f["items"]}
        self.assertIn(rows["SP-INC"]["status"], ("PROVEN", "BMC_PASS"))
        self.assertEqual(rows["F02"]["covered_by"], ["PRP-INC-01"])
        cat = json.loads((rep / "sva_catalog.json").read_text())
        by = {p["id"]: p for p in cat["properties"]}
        self.assertIn("assert property", by["PRP-INC-01"]["sva"])
        self.assertIn("m_q", (rep / "sva_catalog.md").read_text())
        md = (rep / "formalizability.md").read_text()
        self.assertIn("Pre-review formal run", md)
        self.assertTrue((self.project / "formal" / "targets" / "counter" / "formal" / "schemas"
                         / "formal_contract.json").is_file())

    def test_concise_outputs(self) -> None:
        """The default (concise) policy: one human-facing folder, no copies, no synthetic traces."""
        self.apath.write_text(json.dumps(_analysis(self.project), indent=2))
        rc, out, err = _cli("analyze", "--design", self.design, "--run", "--backend", "yosys")
        self.assertEqual(rc, 0, out + err)
        formal = self.project / "formal"
        rep = formal / "reports"
        for name in ("summary.md", "summary.json", "handoff.md", "handoff.json", "junit.xml",
                     "formalizability.md", "sva_catalog.md"):
            self.assertTrue((rep / name).is_file(), name)
        self.assertTrue((formal / ".gitignore").is_file())
        self.assertFalse((formal / "rules").exists())
        tgt = formal / "targets" / "counter" / "formal"
        self.assertFalse((tgt / "rules").exists())
        self.assertFalse((tgt / "tools.json").exists())
        self.assertEqual(sorted(p.name for p in (tgt / "reports").glob("*.md")), [])
        self.assertFalse((tgt / "reports" / "report.json").exists())
        waves = sorted(p.name for p in (rep / "waveforms").glob("*")) if (rep / "waveforms").is_dir() else []
        self.assertTrue(all(n.startswith("COV-") for n in waves), waves)
        summary = json.loads((rep / "summary.json").read_text())
        self.assertIn("preview", summary["run"])
        self.assertFalse(summary["signoff_ready"])
        self.assertIn("Formal verification summary", (rep / "summary.md").read_text())

    def test_evidence_derived_from_inventory_and_multi_id_cells(self) -> None:
        spec = self.project / "spec" / "spec.md"
        spec.write_text(spec.read_text() + "\n| ID | Text |\n|---|---|\n"
                        "| SVA-901 / COV-901 | The counter output never skips a value. |\n")
        doc = _analysis(self.project)
        # one item, two IDs, no source/quote: evidence comes from the inventory
        doc["items"].append({"id": "SVA-901", "kind": "assertion", "spec_ids": ["SVA-901", "COV-901"],
                             "feature": "F02", "statement": "no skipped value",
                             "verdict": "formalizable", "reason_class": "behavioral",
                             "reason": "checked by the counting model property",
                             "covered_by": ["PRP-INC-01"]})
        res, _ = validate(load_manifest(self.design), doc)
        codes = {e["code"] for e in res.errors}
        self.assertNotIn("INVENTORY", codes, res.errors)
        self.assertNotIn("QUOTE", codes, res.errors)
        self.assertNotIn("SOURCE", codes, res.errors)
        item = doc["items"][-1]
        self.assertEqual(item["_evidence"], "inventory")
        self.assertIn("never skips", item["quote"])

    def _hold_items(self) -> tuple[dict, dict]:
        hold = {"id": "SP-HOLD", "kind": "statement", "spec_ids": [], "feature": "F02",
                "source": "L46", "quote": "When `i_inc` is 0, `q` shall hold its value on the next "
                "rising edge of `i_clk`.", "statement": "hold", "verdict": "formalizable",
                "reason_class": "behavioral", "reason": "q holds while increment is disabled.",
                "target": "counter",
                "properties": [{"id": "PRP-HOLD-01", "kind": "next", "role": "assert",
                                "title": "q holds without increment", "trigger": "!i_inc",
                                "expr": "q == prev(q)"},
                               {"id": "PRP-HOLD-02", "kind": "response", "role": "assert",
                                "title": "q holds or increments", "trigger": "i_inc == 1'b0",
                                "response": "(q == prev(q)) || i_inc", "min_delay": 1, "max_delay": 1}]}
        edge = {"id": "SP-EDGE", "kind": "statement", "spec_ids": [], "feature": "F02",
                "source": "L42", "quote": "`q` shall change only on the rising edge of `i_clk`.",
                "statement": "q changes only with an increment", "verdict": "formalizable",
                "reason_class": "behavioral", "reason": "without an increment q keeps its value.",
                "target": "counter",
                "properties": [{"id": "PRP-EDGE-01", "kind": "next", "role": "assert",
                                "title": "no change without increment", "trigger": "i_inc == 1'b0",
                                "expr": "prev(q) == q"}]}
        return hold, edge

    def test_same_check_for_two_spec_points_is_written_once(self) -> None:
        doc = _analysis(self.project)
        hold, edge = self._hold_items()
        doc["items"] += [hold, edge]
        res, _ = validate(load_manifest(self.design), doc)
        dups = [e for e in res.errors if e["code"] == "PROPERTY_DUPLICATE"]
        self.assertEqual(len(dups), 1, res.errors)
        self.assertIn("SP-EDGE", dups[0]["where"])
        self.assertIn("PRP-EDGE-01 checks the same as PRP-HOLD-01", dups[0]["message"])
        self.assertIn('add "PRP-HOLD-01" to `covered_by` of SP-EDGE', dups[0]["message"])

        # The fix: one property, cited by both spec points.
        edge["properties"] = []
        edge["covered_by"] = ["PRP-HOLD-01"]
        self.apath.write_text(json.dumps(doc, indent=2))
        rc, out, err = _cli("analyze", "--design", self.design)
        self.assertEqual(rc, 0, out + err)
        self.assertNotIn("PROPERTY_DUPLICATE", out + err)
        cat = (self.project / "formal" / "reports" / "sva_catalog.md").read_text()
        self.assertIn("Also checks `SP-EDGE`", cat)
        # PRP-HOLD-02 has the same trigger and the same one-cycle window as PRP-HOLD-01:
        # one activation cover for both.
        gen = self.project / "formal" / "targets" / "counter" / "formal" / "src" / "generated"
        harness = json.loads((gen / "fv_manifest.json").read_text())
        acts = [p for p in harness["properties"] if p.get("auto")]
        hold_acts = [p for p in acts if "HOLD" in p["id"]]
        self.assertEqual([p["id"] for p in hold_acts], ["ACT-HOLD-01"], acts)
        by_id = {p["id"]: p for p in harness["properties"]}
        self.assertEqual(by_id["PRP-HOLD-02"].get("activated_by"), "ACT-HOLD-01")
        # Re-checking PRP-HOLD-02 alone also runs the cover it shares.
        rc, out, err = _cli("analyze", "--design", self.design, "--run", "--property", "PRP-HOLD-02")
        self.assertEqual(rc, 0, out + err)
        res = json.loads((self.project / "formal" / "targets" / "counter" / "formal" / "results"
                          / "formal_results.json").read_text())
        st = {p["id"]: p for p in res["properties"]}
        self.assertEqual(st["ACT-HOLD-01"]["status"], "COVERED")
        self.assertEqual(st["PRP-HOLD-02"]["activation"]["status"], "WITNESSED")

    def test_an_implied_property_is_a_warning(self) -> None:
        doc = _analysis(self.project)
        hold, _edge = self._hold_items()
        hold["properties"] = [{"id": "PRP-HOLD-09", "kind": "always", "role": "assert",
                               "title": "model matches while incrementing", "when": "i_inc",
                               "expr": "m_q == q"}]
        doc["items"].append(hold)
        res, _ = validate(load_manifest(self.design), doc)
        self.assertNotIn("PROPERTY_DUPLICATE", {e["code"] for e in res.errors})
        warns = [w for w in res.warnings if w["code"] == "PROPERTY_IMPLIED"]
        self.assertEqual(len(warns), 1, res.warnings)
        self.assertIn("PRP-HOLD-09 is implied by PRP-INC-01", warns[0]["message"])

    def test_overlap_check_stops_at_its_budget(self) -> None:
        import fv_analysis
        doc = _analysis(self.project)
        hold, edge = self._hold_items()
        doc["items"] += [hold, edge]
        old = fv_analysis.OVERLAP_BUDGET_S
        fv_analysis.OVERLAP_BUDGET_S = -1.0
        try:
            res, _ = validate(load_manifest(self.design), doc)
        finally:
            fv_analysis.OVERLAP_BUDGET_S = old
        self.assertNotIn("PROPERTY_DUPLICATE", {e["code"] for e in res.errors})
        warns = [w for w in res.warnings if w["code"] == "PROPERTY_OVERLAP_SKIPPED"]
        self.assertEqual(len(warns), 1, res.warnings)
        self.assertIn("target 'counter'", warns[0]["message"])

    def test_cover_only_item_and_feature_verdict(self) -> None:
        doc = _analysis(self.project)
        # a partially formalizable item whose only property is a cover is a reachability slice
        doc["items"].append({"id": "SP-REACH", "kind": "statement", "spec_ids": [], "feature": "F02",
                             "source": "L52", "quote": "A cycle with `i_inc` 1 and `q` 0 shall be reachable",
                             "statement": "inc from zero reachable", "verdict": "partially_formalizable",
                             "reason_class": "missing_information", "reason": "only reachability is stated here",
                             "missing": [{"info": "what follows", "from": "spec", "recommendation": "state it"}],
                             "target": "counter",
                             "properties": [{"id": "COV-REACH-01", "kind": "cover", "role": "cover",
                                             "title": "inc from zero", "expr": "i_inc && q == 4'd0"}]})
        self.apath.write_text(json.dumps(doc, indent=2))
        rc, out, err = _cli("analyze", "--design", self.design)
        self.assertEqual(rc, 0, out + err)
        f = json.loads((self.project / "formal" / "reports" / "formalizability.json").read_text())
        feats = {x["id"]: x for x in f["features"]}
        self.assertEqual(feats["F02"]["verdict"], "formalizable")   # the feature item's own verdict

    def test_full_mode_keeps_everything(self) -> None:
        d = json.loads(Path(self.design).read_text())
        d["formal"]["artifacts"] = "full"
        Path(self.design).write_text(json.dumps(d, indent=2))
        self.apath.write_text(json.dumps(_analysis(self.project), indent=2))
        rc, out, err = _cli("analyze", "--design", self.design, "--run", "--backend", "yosys")
        self.assertEqual(rc, 0, out + err)
        tgt = self.project / "formal" / "targets" / "counter" / "formal"
        self.assertTrue((tgt / "rules" / "manifest.json").is_file())
        self.assertTrue((tgt / "reports" / "report.md").is_file())

    def test_failing_property_is_listed_as_finding(self) -> None:
        doc = _analysis(self.project)
        doc["items"][1]["properties"][0]["expr"] = "q != 4'd3"   # false: q reaches 3
        doc["items"][1]["findings"] = [{"property": "PRP-INC-01", "owner": "rtl",
                                        "finding": "demonstration finding"}]
        self.apath.write_text(json.dumps(doc, indent=2))
        rc, out, err = _cli("analyze", "--design", self.design, "--run", "--backend", "yosys")
        md = (self.project / "formal" / "reports" / "formalizability.md").read_text()
        self.assertIn("## Findings", md)
        self.assertIn("demonstration finding", md)
        summary = (self.project / "formal" / "reports" / "summary.md").read_text()
        self.assertIn("PRP-INC-01", summary.split("## Needs attention", 1)[1])
        handoff = json.loads((self.project / "formal" / "reports" / "handoff.json").read_text())
        self.assertIn("demonstration finding", [h["summary"] for h in handoff["items"]])
        # the failing property keeps its work directory for triage
        build = self.project / "formal" / "targets" / "counter" / "formal" / "build"
        self.assertTrue(any("prp_inc_01" in str(p).lower() for p in build.rglob("*")))

    def test_approval_and_ordered_run(self) -> None:
        self.apath.write_text(json.dumps(_analysis(self.project), indent=2))
        rc, out, err = _cli("analyze", "--design", self.design)
        self.assertEqual(rc, 0, out + err)
        rc, out, err = _cli("all", "--design", self.design, "--backend", "yosys")
        self.assertNotEqual(rc, 0)          # not approved yet
        rc, dig, err = _cli("approve-sva", "--design", self.design, "--print-digest")
        self.assertEqual(rc, 0, err)
        rc, out, err = _cli("approve-sva", "--design", self.design, "--reviewer", "Jane",
                            "--confirm", dig.strip()[:12])
        self.assertEqual(rc, 0, out + err)
        rc, out, err = _cli("all", "--design", self.design, "--backend", "yosys")
        self.assertEqual(rc, 0, out + err)
        self.assertIn("pipeline: PASS", out)


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class BlackboxTests(unittest.TestCase):
    def test_target_with_undefined_cell_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _project(Path(tmp))
            rtl = project / "src" / "rtl"
            src = (rtl / "counter.sv").read_text()
            src = src.replace("endmodule", "  LIB_CELL_SYNC u_cell (.D(i_inc), .Q());\nendmodule")
            (rtl / "counter.sv").write_text(src)
            design = str(project / "formal" / "design.json")
            res, _ = validate(load_manifest(design), _analysis(project))
            self.assertIn("BLACKBOX", {e["code"] for e in res.errors}, res.errors)


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class OutputDirectoryTests(unittest.TestCase):
    def _copy_inputs(self, tmp: Path) -> None:
        shutil.copytree(COUNTER / "spec", tmp / "spec")
        shutil.copytree(COUNTER / "src", tmp / "src")

    def test_init_without_project_uses_the_current_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._copy_inputs(tmp)
            run = tmp / "run"
            run.mkdir()
            p = subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), "init", "--top", "counter",
                                "--spec", "../spec/spec.md", "--rtl", "../src/rtl/filelist.f"],
                               cwd=str(run), capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertTrue((run / "formal" / "design.json").is_file())
            self.assertTrue((run / "formal" / "spec" / "spec_points.md").is_file())
            self.assertIn("current directory", p.stdout)

    def test_out_dir_receives_every_generated_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self._copy_inputs(tmp)
            proj, outs = tmp / "proj", tmp / "outs"
            rc, out, err = _cli("init", "--project", str(proj), "--out-dir", str(outs), "--top", "counter",
                                "--spec", str(tmp / "spec" / "spec.md"),
                                "--rtl", str(tmp / "src" / "rtl" / "filelist.f"))
            self.assertEqual(rc, 0, out + err)
            files = sorted(str(f.relative_to(proj)) for f in proj.rglob("*") if f.is_file())
            self.assertEqual(files, ["formal/design.json", "formal/spec/spec_analysis.json",
                                     "formal/tools.json"])
            design = proj / "formal" / "design.json"
            d = json.loads(design.read_text())
            d.setdefault("formal", {})["depth"] = 20
            design.write_text(json.dumps(d, indent=2))
            (proj / "formal" / "spec" / "spec_analysis.json").write_text(json.dumps(_analysis(tmp), indent=2))
            rc, out, err = _cli("analyze", "--design", str(design))
            self.assertEqual(rc, 0, out + err)
            self.assertTrue((outs / "formal" / "reports" / "formalizability.md").is_file())
            self.assertTrue((outs / "formal" / "reports" / "sva_catalog.md").is_file())
            self.assertTrue((outs / "formal" / "targets" / "counter" / "formal" / "design.json").is_file())
            self.assertFalse((proj / "formal" / "reports").exists())
            self.assertFalse((proj / "formal" / "targets").exists())


@unittest.skipUnless(HAS_YOSYS, "yosys is not installed")
class InitFailureTests(unittest.TestCase):
    def test_unreadable_rtl_exits_4_and_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            shutil.copytree(COUNTER / "spec", tmp / "spec")
            shutil.copytree(COUNTER / "src", tmp / "src")
            rtl = tmp / "src" / "rtl" / "counter.sv"
            rtl.write_text(rtl.read_text().replace("endmodule", "  this is not verilog ;\nendmodule"))
            proj = tmp / "proj"
            rc, out, err = _cli("init", "--project", str(proj), "--top", "counter", "--frontend", "yosys",
                                "--spec", str(tmp / "spec" / "spec.md"),
                                "--rtl", str(tmp / "src" / "rtl" / "filelist.f"))
            self.assertEqual(rc, 4, out + err)
            self.assertIn("RTL_NOT_READABLE", err)
            self.assertFalse((proj / "formal").exists())
