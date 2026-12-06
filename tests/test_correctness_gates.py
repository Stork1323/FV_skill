"""Backend selection, feature-correctness, handoff and human-gate tests."""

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

from fv_common import load_manifest  # noqa: E402
from fv_coverage import apply_activation, contract_gaps, feature_correctness  # noqa: E402
from fv_handoff import build as build_handoff  # noqa: E402
from fv_questions import _answer_problem, question_sha256  # noqa: E402

COUNTER = SKILL / "examples" / "counter"


def _cli(*args: str, env: dict | None = None, stdin: str | None = None) -> tuple[int, str, str]:
    e = os.environ.copy()
    e.pop("FV_ALLOW_MISSING_SVA_APPROVAL", None)
    if env:
        e.update(env)
    proc = subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), *args], cwd=str(SKILL),
                          capture_output=True, text=True, env=e, input=stdin or "")
    return proc.returncode, proc.stdout, proc.stderr


def _copy_counter(tmp: Path) -> Path:
    dest = tmp / "counter"
    shutil.copytree(COUNTER, dest, ignore=shutil.ignore_patterns("build"))
    return dest


def _path_without(*names: str) -> str:
    """PATH with every directory that provides one of `names` removed."""
    keep = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if any((Path(d) / n).exists() for n in names):
            continue
        keep.append(d)
    return os.pathsep.join(keep)


class BackendSelectionTests(unittest.TestCase):
    def test_tools_json_is_never_rewritten(self) -> None:
        from fv_tools import load_tools
        with tempfile.TemporaryDirectory() as tmp:
            project = _copy_counter(Path(tmp))
            tools_path = project / "formal" / "tools.json"
            data = json.loads(tools_path.read_text())
            data["default"] = "symbiyosys"
            tools_path.write_text(json.dumps(data))
            before = tools_path.read_bytes()
            tools = load_tools(load_manifest(project / "formal" / "design.json"))
            self.assertEqual(tools["default"], "symbiyosys")
            self.assertEqual(tools_path.read_bytes(), before)

    def test_missing_q3aformal_asks_user_with_exit_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _copy_counter(Path(tmp))
            design = project / "formal" / "design.json"
            env = {"PATH": _path_without("q3aformal", "q3aformal-sourcecheck"),
                   "FV_ALLOW_MISSING_SVA_APPROVAL": "1"}
            env.pop("Q3AFORMAL_HOME", None)
            rc, out, err = _cli("run", "--design", str(design), "--quiet", env=env)
            self.assertEqual(rc, 3, out + err)
            self.assertIn("BACKEND_UNAVAILABLE", err)
            self.assertIn("USER DECISION REQUIRED", err)
            self.assertIn("Install Q3AFORMAL", err)
            self.assertIn("--backend symbiyosys", err)
            decision = json.loads((project / "formal" / "reports" / "backend_decision.json").read_text())
            self.assertEqual(decision["status"], "USER_DECISION_REQUIRED")
            self.assertEqual(decision["backend"], "q3aformal")
            ids = [o["id"] for o in decision["options"]]
            self.assertIn("install_q3aformal", ids)
            self.assertIn("switch_symbiyosys", ids)
            self.assertIn("switch_vc_formal", ids)
            # No result was fabricated.
            self.assertFalse((project / "formal" / "results" / "formal_results.json").exists()
                             and "q3aformal" in (project / "formal" / "results" / "formal_results.json").read_text())

    def test_pipeline_preflight_stops_before_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _copy_counter(Path(tmp))
            design = project / "formal" / "design.json"
            env = {"PATH": _path_without("q3aformal", "q3aformal-sourcecheck"),
                   "FV_ALLOW_MISSING_SVA_APPROVAL": "1"}
            rc, out, err = _cli("all", "--design", str(design), "--quiet", env=env)
            self.assertEqual(rc, 3, out + err)
            self.assertIn("BACKEND_UNAVAILABLE", err)

    def test_explicit_disabled_commercial_backend_is_a_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = _copy_counter(Path(tmp))
            design = project / "formal" / "design.json"
            rc, out, err = _cli("run", "--design", str(design), "--backend", "vc_formal",
                                "--quiet", env={"FV_ALLOW_MISSING_SVA_APPROVAL": "1"})
            self.assertEqual(rc, 3, out + err)
            self.assertIn("disabled", err)


def _prop(pid, role, status, req="REQ-001", **kw):
    d = {"id": pid, "role": role, "status": status, "req": req, "feature": "F01",
         "severity": "error", "depth": 10}
    d.update(kw)
    return d


class ActivationTests(unittest.TestCase):
    def test_bounded_pass_with_unreached_trigger_is_vacuous(self) -> None:
        props = [
            _prop("PRP-REQ-001-01", "assert", "BMC_PASS", kind="next", trigger="a && b"),
            _prop("ACT-REQ-001-01", "cover", "NOT_REACHED_WITHIN_BOUND", auto=True,
                  activates="PRP-REQ-001-01", expr="a && b"),
        ]
        summary = apply_activation(props)
        self.assertEqual(props[0]["status"], "VACUOUS_PASS")
        self.assertEqual(props[0]["pre_vacuity_status"], "BMC_PASS")
        self.assertEqual(summary["vacuous"], 1)

    def test_proven_with_unreached_witness_is_unchecked_not_vacuous(self) -> None:
        props = [
            _prop("PRP-REQ-001-01", "assert", "PROVEN", kind="next", trigger="q == 15"),
            _prop("ACT-REQ-001-01", "cover", "NOT_REACHED_WITHIN_BOUND", auto=True,
                  activates="PRP-REQ-001-01", expr="q == 15"),
        ]
        apply_activation(props)
        self.assertEqual(props[0]["status"], "PROVEN")
        self.assertEqual(props[0]["activation"]["status"], "UNCHECKED")

    def test_proven_unreachable_trigger_is_vacuous_even_when_proven(self) -> None:
        props = [
            _prop("PRP-REQ-001-01", "assert", "PROVEN", kind="always", when="x"),
            _prop("COV-REQ-001-01", "cover", "PROVEN_UNREACHABLE", expr="x"),
        ]
        apply_activation(props)
        self.assertEqual(props[0]["status"], "VACUOUS_PASS")

    def test_explicit_cover_with_same_condition_witnesses(self) -> None:
        props = [
            _prop("PRP-REQ-001-01", "assert", "PROVEN", kind="always", when="(i_req)"),
            _prop("COV-REQ-001-01", "cover", "COVERED", expr="i_req"),
        ]
        apply_activation(props)
        self.assertEqual(props[0]["activation"]["status"], "WITNESSED")

    def test_backend_vacuity_detection_is_honoured(self) -> None:
        props = [_prop("PRP-REQ-001-01", "assert", "PROVEN", kind="next", trigger="t",
                       vacuity="DETECTED")]
        apply_activation(props)
        self.assertEqual(props[0]["status"], "VACUOUS_PASS")

    def test_unconditional_assert_needs_no_witness(self) -> None:
        props = [_prop("PRP-REQ-001-01", "assert", "PROVEN", kind="always", expr="q < 16")]
        apply_activation(props)
        self.assertEqual(props[0]["activation"]["status"], "UNCONDITIONAL")


class FeatureCorrectnessTests(unittest.TestCase):
    BUNDLE = {
        "features": [{"id": "F01", "class": "Mandatory", "requirements": ["REQ-001", "REQ-002"]},
                     {"id": "F02", "class": "Mandatory", "requirements": ["REQ-003"]},
                     {"id": "F03", "class": "Optional", "requirements": ["REQ-004"]}],
        "requirements": [{"id": "REQ-001", "clarity": "clear", "sva_hint": "next"},
                         {"id": "REQ-002", "clarity": "clear", "sva_hint": "always"},
                         {"id": "REQ-003", "clarity": "ambiguous", "sva_hint": "response"},
                         {"id": "REQ-004", "clarity": "clear", "sva_hint": "always"}],
    }

    def test_verdicts(self) -> None:
        reqs = [{"id": "REQ-001", "disposition": "formalized", "status": "PROVEN"},
                {"id": "REQ-002", "disposition": "formalized", "status": "PROVEN"},
                {"id": "REQ-003", "disposition": "out_of_scope", "status": "OUT_OF_SCOPE"},
                {"id": "REQ-004", "disposition": "out_of_scope", "status": "OUT_OF_SCOPE"}]
        props = [
            _prop("PRP-REQ-001-01", "assert", "PROVEN", req="REQ-001",
                  activation={"status": "WITNESSED"}),
            _prop("PRP-REQ-002-01", "assert", "PROVEN", req="REQ-002",
                  activation={"status": "UNCONDITIONAL"}),
            _prop("COV-REQ-001-01", "cover", "COVERED", req="REQ-001"),
        ]
        doc = feature_correctness(self.BUNDLE, reqs, props, {"questions": [
            {"requirement": "REQ-003", "status": "open"}]})
        v = {f["id"]: f for f in doc["features"]}
        self.assertEqual(v["F01"]["verdict"], "DEMONSTRATED")
        self.assertEqual(v["F02"]["verdict"], "BLOCKED_BY_QUESTION")
        self.assertTrue(v["F02"]["blocking"])
        self.assertEqual(v["F03"]["verdict"], "NOT_CHECKED")
        self.assertFalse(v["F03"]["blocking"])  # optional feature

    def test_vacuous_pass_makes_feature_failing(self) -> None:
        reqs = [{"id": "REQ-001", "disposition": "formalized", "status": "VACUOUS_PASS"},
                {"id": "REQ-002", "disposition": "formalized", "status": "PROVEN"}]
        props = [_prop("PRP-REQ-001-01", "assert", "VACUOUS_PASS", req="REQ-001"),
                 _prop("PRP-REQ-002-01", "assert", "PROVEN", req="REQ-002")]
        doc = feature_correctness(self.BUNDLE, reqs, props)
        self.assertEqual(doc["features"][0]["verdict"], "FAILING")

    def test_activation_witnesses_alone_are_partial(self) -> None:
        reqs = [{"id": "REQ-001", "disposition": "formalized", "status": "PROVEN"},
                {"id": "REQ-002", "disposition": "formalized", "status": "PROVEN"}]
        props = [
            _prop("PRP-REQ-001-01", "assert", "PROVEN", req="REQ-001",
                  activation={"status": "WITNESSED"}),
            _prop("PRP-REQ-002-01", "assert", "PROVEN", req="REQ-002",
                  activation={"status": "UNCONDITIONAL"}),
            {**_prop("ACT-REQ-001-01", "cover", "COVERED", req="REQ-001"), "auto": True},
        ]
        f01 = feature_correctness(self.BUNDLE, reqs, props)["features"][0]
        self.assertEqual(f01["verdict"], "PARTIAL")
        self.assertFalse(f01["blocking"])
        self.assertIn("main scenario", " ".join(f01["reasons"]))
        props.append(_prop("COV-REQ-001-01", "cover", "COVERED", req="REQ-001"))
        f01 = feature_correctness(self.BUNDLE, reqs, props)["features"][0]
        self.assertEqual(f01["verdict"], "DEMONSTRATED")
        self.assertEqual(f01["scenario_covers"], ["COV-REQ-001-01"])

    def test_contract_gap_for_unchecked_mandatory_feature(self) -> None:
        contract = {"requirements": [{"id": "REQ-001", "disposition": "not_formalizable"},
                                     {"id": "REQ-002", "disposition": "not_formalizable"}],
                    "properties": []}
        gaps = contract_gaps(self.BUNDLE, contract)
        codes = {(g["code"], g["feature"]) for g in gaps}
        self.assertIn(("FEATURE_NOT_CHECKED", "F01"), codes)
        self.assertIn(("CLEAR_REQUIREMENT_EXCLUDED", "F01"), codes)
        # F02 only has an ambiguous requirement: it is a question, not a contract gap.
        self.assertNotIn(("FEATURE_NOT_CHECKED", "F02"), codes)


class AnswerAndHandoffTests(unittest.TestCase):
    Q = "Does hold apply during reset?"

    def _ans(self, **kw):
        a = {"status": "answered", "answer": "Only in normal operation.",
             "answered_by": "Jane Engineer", "question_sha256": question_sha256("REQ-002", self.Q)}
        a.update(kw)
        return a

    def test_valid_answer(self) -> None:
        self.assertEqual(_answer_problem(self._ans(), "REQ-002", self.Q), "")

    def test_rejected_answers(self) -> None:
        self.assertIn("empty", _answer_problem(self._ans(answer=""), "REQ-002", self.Q))
        self.assertIn("answered_by", _answer_problem(self._ans(answered_by=""), "REQ-002", self.Q))
        self.assertIn("verification agent",
                      _answer_problem(self._ans(answered_by="formal-sva"), "REQ-002", self.Q))
        self.assertIn("not bound",
                      _answer_problem(self._ans(question_sha256=""), "REQ-002", self.Q))
        self.assertIn("changed",
                      _answer_problem(self._ans(), "REQ-002", self.Q + " (reworded)"))
        self.assertIn("object", _answer_problem("yes", "REQ-002", self.Q))

    def test_handoff_routes_items_to_owners(self) -> None:
        questions = {"questions": [
            {"id": "Q-REQ-002-01", "requirement": "REQ-002", "feature": "F01", "owner": "spec_agent",
             "severity": "blocking", "status": "open", "question": self.Q},
            {"id": "Q-REQ-009-01", "requirement": "REQ-009", "feature": "F02", "owner": "rtl_agent",
             "severity": "advisory", "status": "open", "question": "Is o_busy registered?"}]}
        results = {"properties": [
            _prop("PRP-REQ-001-01", "assert", "FAIL", counterexample=["step 3: q=5"]),
            _prop("PRP-REQ-003-01", "assert", "VACUOUS_PASS", activation={"condition": "a"}),
            _prop("ASM-REQ-004-01", "assume", "VACUOUS"),
        ]}
        doc = build_handoff({"_paths": {}}, questions, results, None)
        groups = {(i["kind"], i["group"], i["recipient"]) for i in doc["items"]}
        self.assertIn(("clarification", "spec", "spec_generation_skill"), groups)
        self.assertIn(("clarification", "rtl", "rtl_generation_skill"), groups)
        self.assertIn(("counterexample", "rtl", "rtl_generation_skill"), groups)
        self.assertIn(("vacuous_pass", "verification", "verification_engineer"), groups)
        self.assertIn(("unsatisfiable_assumption", "verification", "verification_engineer"), groups)
        self.assertEqual(doc["status"], "BLOCKED")
        self.assertIn("must not answer", doc["rule"])


@unittest.skipUnless(shutil.which("yosys"), "yosys is not installed")
class HumanGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.project = _copy_counter(Path(self.tmp.name))
        self.design = str(self.project / "formal" / "design.json")
        rc, out, err = _cli("render", "--design", self.design, "--quiet")
        self.assertEqual(rc, 0, out + err)
        rc, out, err = _cli("catalog", "--design", self.design)
        self.assertIn(rc, (0, 1), out + err)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _digest(self) -> str:
        rc, out, err = _cli("approve-sva", "--design", self.design, "--print-digest")
        self.assertEqual(rc, 0, out + err)
        return out.strip().splitlines()[-1]

    def test_non_interactive_approval_requires_confirm(self) -> None:
        rc, out, err = _cli("approve-sva", "--design", self.design, "--reviewer", "Jane")
        self.assertEqual(rc, 1, out + err)
        self.assertIn("--confirm", err)

    def test_non_interactive_run_prints_digest_and_command(self) -> None:
        # No stdin terminal and no controlling terminal (subprocess with
        # start_new_session): the reviewer gets the digest and the command.
        e = os.environ.copy()
        e.pop("FV_ALLOW_MISSING_SVA_APPROVAL", None)
        proc = subprocess.run([sys.executable, str(SCRIPTS / "fv.py"), "approve-sva", "--design",
                               self.design, "--reviewer", "Jane Doe"], cwd=str(SKILL),
                              capture_output=True, text=True, env=e, stdin=subprocess.DEVNULL,
                              start_new_session=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        dig = self._digest()
        self.assertIn(dig, proc.stderr)
        self.assertIn(f"--confirm {dig[:12]}", proc.stderr)
        self.assertIn("'Jane Doe'", proc.stderr)
        self.assertFalse((self.project / "formal" / "spec" / "sva_approval.json").exists())

    def test_wrong_digest_is_rejected(self) -> None:
        rc, out, err = _cli("approve-sva", "--design", self.design, "--reviewer", "Jane",
                            "--confirm", "000000000000")
        self.assertEqual(rc, 1, out + err)

    def test_agent_like_reviewer_is_rejected(self) -> None:
        rc, out, err = _cli("approve-sva", "--design", self.design, "--reviewer",
                            "Claude agent", "--confirm", self._digest()[:12])
        self.assertEqual(rc, 1, out + err)
        self.assertIn("AI agent", err)

    def test_confirmed_approval_is_recorded(self) -> None:
        dig = self._digest()
        rc, out, err = _cli("approve-sva", "--design", self.design, "--reviewer", "Jane",
                            "--confirm", dig[:12])
        self.assertEqual(rc, 0, out + err)
        ap = json.loads((self.project / "formal" / "spec" / "sva_approval.json").read_text())
        self.assertEqual(ap["sva_digest"], dig)
        self.assertEqual(ap["approved_via"], "flag")

    def test_hook_blocks_agent_gate_actions(self) -> None:
        hook = SKILL / "hooks" / "guard_human_gates.py"
        cases = [
            ({"tool_name": "Bash", "tool_input": {"command": "python3 fv.py approve-sva --design d --reviewer x"}}, 2),
            ({"tool_name": "Bash", "tool_input": {"command": "python3 fv.py approve-sva --design d --print-digest"}}, 0),
            ({"tool_name": "Write", "tool_input": {"file_path": "/p/formal/spec/answers.json"}}, 2),
            ({"tool_name": "Edit", "tool_input": {"file_path": "/p/formal/spec/sva_approval.json"}}, 2),
            ({"tool_name": "Write", "tool_input": {"file_path": "/p/formal/spec/requirements.md"}}, 0),
        ]
        for event, expected in cases:
            proc = subprocess.run([sys.executable, str(hook)], input=json.dumps(event),
                                  capture_output=True, text=True)
            self.assertEqual(proc.returncode, expected, (event, proc.stderr))


if __name__ == "__main__":
    unittest.main()
