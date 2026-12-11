"""One behaviour, one property: meaning-level duplicate detection (fv_equiv) and its uses."""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))

import fv_equiv  # noqa: E402
from fv_equiv import CompareBudget, claim, condition, duplicates, implication_shaped  # noqa: E402
from fv_render import activation_covers  # noqa: E402

PORTS = {
    "valid": {"width": 1}, "ready": {"width": 1}, "en": {"width": 1},
    "addr": {"width": 4}, "data": {"width": 8}, "s": {"width": 4, "signed": True},
}
DESIGN = {"clock": {"signal": "clk", "edge": "posedge"},
          "reset": {"signal": "rst_n", "active": "low", "kind": "async"}}


def same(a: str, b: str) -> bool:
    return condition(a, ports=PORTS).same(condition(b, ports=PORTS))


class ConditionTests(unittest.TestCase):
    def test_equivalent_forms(self) -> None:
        for a, b in [
            ("(!valid) || (addr[1:0] == 2'b00)", "addr[1:0] == 0 || !valid"),
            ("!valid || ready", "!(valid && !ready)"),
            ("valid == 1'b0", "!valid"),
            ("valid != 1'b1", "!valid"),
            ("addr == 4'b0000", "!addr"),
            ("addr != 0", "addr"),
            ("en && valid && (addr == 4'h5)", "addr == 4'd5 && valid && en"),
            ("addr > 4'd2", "4'd2 < addr"),
            ("valid & ready", "valid && ready"),
            ("valid ^ ready", "valid != ready"),
            ("valid ? ready : !ready", "valid == ready"),
            ("prev(data) + 8'd1 == data", "data == 8'd1 + prev(data)"),
            ("(i_mode <= 3'd4)", "i_mode <= 3'd4"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertTrue(same(a, b))

    def test_different_meanings_are_kept_apart(self) -> None:
        for a, b in [
            ("addr == 1", "addr"),                    # multi-bit: == 1 is not "non-zero"
            ("addr >= 4'd2", "addr > 4'd2"),
            ("addr & data", "addr && data"),          # bitwise on vectors
            ("{valid, ready} == 2'b10", "{ready, valid} == 2'b10"),
            ("s < 0", "s < 4'd0"),                    # signed vs unsigned comparison
            ("valid", "valid && ready"),
            ("unknown_a", "unknown_b"),
        ]:
            with self.subTest(a=a, b=b):
                self.assertFalse(same(a, b))

    def test_unknown_width_is_never_assumed_one_bit(self) -> None:
        self.assertFalse(condition("x == 1'b1").same(condition("x")))
        self.assertTrue(condition("x == 1'b0").same(condition("!x")))   # zero test is exact

    def test_implication(self) -> None:
        strong = condition("o_wr == (i_wr && !o_full)", ports={"o_wr": {"width": 1},
                                                              "i_wr": {"width": 1},
                                                              "o_full": {"width": 1}})
        weak = condition("i_wr && o_full", "!o_wr", combine="implies",
                         ports={"o_wr": {"width": 1}, "i_wr": {"width": 1}, "o_full": {"width": 1}})
        self.assertTrue(strong.implies(weak))
        self.assertFalse(weak.implies(strong))

    def test_unparsable_expressions_compare_by_text(self) -> None:
        self.assertTrue(condition("$countones(x) == 1").same(condition("$countones( x )==1")))
        self.assertFalse(condition("$countones(x) == 1").same(condition("$countones(y) == 1")))


class ParityTests(unittest.TestCase):
    """A chain of one-bit XORs (CRC/parity references) stays linear in size."""
    PORTS = {"x": {"width": 32}, "y": {"width": 1}, "z": {"width": 1},
             "a": {"width": 1}, "b": {"width": 1}, "c": {"width": 1}}

    def same(self, a: str, b: str) -> bool:
        return condition(a, ports=self.PORTS).same(condition(b, ports=self.PORTS))

    @staticmethod
    def parity(y: str, idx) -> dict:
        return {"id": f"P{y}", "kind": "always", "role": "assert",
                "expr": f"{y} == (" + " ^ ".join(f"x[{i}]" for i in idx) + ")"}

    def test_parity_meaning(self) -> None:
        for a, b in [("a ^ b ^ c", "c ^ (b ^ a)"),
                     ("a ^ b ^ a", "b"),
                     ("!a ^ b", "!(a ^ b)"),
                     ("a ^ 1'b1", "!a"),
                     ("y == (a ^ b)", "(y ^ a) == b"),
                     ("(a ^ b) && c", "c && (a != b)")]:
            with self.subTest(a=a, b=b):
                self.assertTrue(self.same(a, b))
        for a, b in [("a ^ b", "a ^ c"), ("a ^ b ^ c", "a ^ b"), ("a ^ b", "a || b")]:
            with self.subTest(a=a, b=b):
                self.assertFalse(self.same(a, b))

    def test_long_xor_chains_do_not_blow_up(self) -> None:
        for n in (18, 32):
            t = time.monotonic()
            dup = duplicates([self.parity("y", range(n)), self.parity("z", range(n))], self.PORTS)
            self.assertEqual(dup, [])
            dup = duplicates([self.parity("y", range(n)), self.parity("y", reversed(range(n)))],
                             self.PORTS)
            self.assertEqual(len(dup), 1, n)
            self.assertLess(time.monotonic() - t, 2.0, n)

    def test_large_formulas_fall_back_to_structure(self) -> None:
        # More atoms than truth tables allow: equal structure is still found, a different
        # chain is never called equal.
        self.assertTrue(self.same(" ^ ".join(f"x[{i}]" for i in range(24)),
                                  " ^ ".join(f"x[{i}]" for i in reversed(range(24)))))
        self.assertFalse(self.same(" ^ ".join(f"x[{i}]" for i in range(24)),
                                   " ^ ".join(f"x[{i}]" for i in range(1, 25))))

    def test_deadline(self) -> None:
        props = [self.parity("y", range(4)), self.parity("z", range(4))]
        with self.assertRaises(CompareBudget):
            duplicates(props, self.PORTS, deadline=time.monotonic() - 1)


class CoverShapeTests(unittest.TestCase):
    def test_implication_shaped_covers(self) -> None:
        for text in ("!a || b", "a ? b : 1'b1", "a ? 1'b1 : b", "v && (!r || d)"):
            self.assertTrue(implication_shaped(text), text)
        self.assertTrue(implication_shaped("valid", "!ready || done"))
        for text in ("a && b", "(addr == 0) || full", "!(a && b)", "x == 0", "(a || b) && c"):
            self.assertFalse(implication_shaped(text), text)


class ClaimTests(unittest.TestCase):
    def test_forms_of_one_claim(self) -> None:
        props = [
            {"id": "A", "role": "assert", "kind": "always", "when": "valid", "expr": "ready"},
            {"id": "B", "role": "assert", "kind": "always", "expr": "!valid || ready"},
            {"id": "C", "role": "assert", "kind": "next", "trigger": "valid", "expr": "ready"},
            {"id": "D", "role": "assert", "kind": "response", "trigger": "valid", "response": "ready",
             "min_delay": 1, "max_delay": 1},
            {"id": "E", "role": "cover", "kind": "cover", "when": "valid", "expr": "ready"},
            {"id": "F", "role": "cover", "kind": "cover", "expr": "ready && valid"},
            {"id": "G", "role": "assert", "kind": "always", "when": "valid", "expr": "ready", "clock": "clk"},
        ]
        pairs = [(d["id"], f["id"]) for d, f in duplicates(props, PORTS, "clk", "rst_n")]
        self.assertEqual(pairs, [("B", "A"), ("D", "C"), ("F", "E"), ("G", "A")])

    def test_differences_that_matter(self) -> None:
        base = {"role": "assert", "kind": "always", "when": "valid", "expr": "ready"}
        variants = [
            {**base, "role": "assume"},
            {**base, "clock": "clk_b"},
            {**base, "reset": "rst_b_n"},
            {**base, "disable_reset": False},
            {"role": "assert", "kind": "response", "trigger": "valid", "response": "ready",
             "min_delay": 1, "max_delay": 2},
            {"role": "assert", "kind": "stability", "trigger": "valid", "signal": "data", "cycles": 2},
            {"role": "assert", "kind": "stability", "trigger": "valid", "signal": "data", "cycles": 3},
        ]
        claims = [claim(base, PORTS, "clk", "rst_n")] + [claim(v, PORTS, "clk", "rst_n") for v in variants]
        for i, a in enumerate(claims):
            for b in claims[i + 1:]:
                self.assertFalse(a.same(b), (a.key, b.key))


class ActivationCoverTests(unittest.TestCase):
    def test_assertions_with_one_trigger_share_one_cover(self) -> None:
        props = [
            {"id": "PRP-A-01", "role": "assert", "kind": "next", "trigger": "valid && en", "expr": "ready"},
            {"id": "PRP-A-02", "role": "assert", "kind": "response", "trigger": "en && valid",
             "response": "!ready", "min_delay": 1, "max_delay": 1},
            {"id": "PRP-A-03", "role": "assert", "kind": "always", "when": "valid", "expr": "addr != 0"},
            {"id": "PRP-A-04", "role": "assert", "kind": "next", "trigger": "valid && en", "expr": "ready",
             "clock": "clk_b"},
        ]
        aux, matched = activation_covers(props, DESIGN, PORTS)
        self.assertEqual([c["id"] for c in aux], ["ACT-A-01", "ACT-A-03", "ACT-A-04"])
        self.assertEqual(matched, {"PRP-A-02": "ACT-A-01"})
        self.assertIn("PRP-A-02", aux[0]["title"])

    def test_an_equivalent_explicit_cover_is_reused(self) -> None:
        props = [
            {"id": "COV-A-01", "role": "cover", "kind": "cover", "expr": "en == 1'b1 && valid"},
            {"id": "PRP-A-01", "role": "assert", "kind": "always", "when": "valid && en", "expr": "ready"},
        ]
        aux, matched = activation_covers(props, DESIGN, PORTS)
        self.assertEqual(aux, [])
        self.assertEqual(matched, {"PRP-A-01": "COV-A-01"})

    def test_a_plain_cover_does_not_witness_a_multi_cycle_check(self) -> None:
        # A next/response attempt must run to its end inside the bound; a cover of the
        # trigger alone can be reached in the last cycle, where the attempt is cut off.
        props = [
            {"id": "COV-A-01", "role": "cover", "kind": "cover", "expr": "en && valid"},
            {"id": "PRP-A-01", "role": "assert", "kind": "next", "trigger": "valid && en", "expr": "ready"},
        ]
        aux, matched = activation_covers(props, DESIGN, PORTS)
        self.assertEqual(matched, {})
        self.assertEqual([(c["id"], c["window"]) for c in aux], [("ACT-A-01", 1)])

    def test_auto_covers_with_different_windows_are_not_shared(self) -> None:
        props = [
            {"id": "PRP-A-01", "role": "assert", "kind": "next", "trigger": "valid", "expr": "ready"},
            {"id": "PRP-A-02", "role": "assert", "kind": "response", "trigger": "valid",
             "response": "!ready", "min_delay": 2, "max_delay": 3},
            {"id": "PRP-A-03", "role": "assert", "kind": "stability", "trigger": "valid",
             "signal": "data", "cycles": 3},
        ]
        aux, matched = activation_covers(props, DESIGN, PORTS)
        self.assertEqual([c.get("window") for c in aux], [1, 3])
        self.assertEqual(matched, {"PRP-A-03": "ACT-A-02"})

    def test_auto_covers_at_different_depths_are_not_shared(self) -> None:
        props = [
            {"id": "PRP-A-01", "role": "assert", "kind": "next", "trigger": "valid", "expr": "ready"},
            {"id": "PRP-A-02", "role": "assert", "kind": "next", "trigger": "valid", "expr": "en",
             "depth": 30},
        ]
        aux, matched = activation_covers(props, DESIGN, PORTS)
        self.assertEqual(len(aux), 2)
        self.assertEqual(matched, {})


if __name__ == "__main__":
    unittest.main()
