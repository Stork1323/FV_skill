"""Meaning-level comparison of contract properties.

Two properties on the same verification target make the *same claim* when they
have the same role, are sampled on the same clock, handle reset the same way,
use the same timing (delays, stability cycles) and their conditions are
logically equivalent.  Text is not compared: ``!valid || aligned`` (kind
``always``), ``when: valid, expr: aligned`` and ``aligned || (valid == 1'b0)``
are one claim.

How conditions are compared:

* every expression is parsed (the contract language: SystemVerilog operators,
  selects, concatenation, ``prev``/``rose``/``fell``/``stable``/``onehot``);
* the boolean structure (``&&``, ``||``, ``!``, ``?:``, comparisons with zero,
  and bitwise operators on one-bit operands) is kept; every other sub-expression
  becomes an *atom*, written in a canonical form (operands of commutative
  operators sorted, ``a > b`` written ``b < a``, literals by value);
* two conditions are equivalent when their truth tables over the atoms agree.

Formulas are DAGs: a sub-formula used twice (the condition of ``?:``) is one
shared object, and every walk over a formula visits each shared node once.
``^`` on one-bit operands is a native n-ary parity node, so a long XOR chain
(a CRC or parity reference) stays linear in size.  When the truth tables would
be too large (more than ``MAX_ATOMS`` atoms, or more than ``MAX_TABLE_BITS``
bits across all nodes) conditions are compared by their canonical structure
instead, which is safe: it never calls two different conditions equal.
``duplicates`` takes an optional deadline and raises ``CompareBudget`` when it
passes, so a caller can skip the check instead of waiting.

Atoms are treated as independent, so the check never calls two different
conditions equivalent (it can miss an equivalence that depends on what an atom
means, which is safe for duplicate detection).  An expression that cannot be
parsed is compared by its whitespace-free text.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any

from fv_contract import tokenize

MAX_ATOMS = 20          # truth tables up to 2**20 rows (bit-parallel, fast)
MAX_TABLE_BITS = 1 << 28   # nodes x rows: about 32 MiB of truth tables per comparison


class CompareBudget(Exception):
    """The comparison ran past its deadline."""

ASSOC = {"&&", "||", "&", "|", "^", "+", "*"}
COMMUTATIVE = ASSOC | {"~^", "==", "!=", "===", "!=="}
BIN_PREC = {
    "||": 1, "&&": 2, "|": 3, "^": 4, "~^": 4, "&": 5,
    "==": 6, "!=": 6, "===": 6, "!==": 6,
    "<": 7, "<=": 7, ">": 7, ">=": 7,
    "<<": 8, ">>": 8, "<<<": 8, ">>>": 8,
    "+": 9, "-": 9, "*": 10, "/": 10, "%": 10, "**": 11,
}
ONE_BIT_FUNCS = {"rose", "fell", "stable", "onehot", "onehot0"}


class ParseError(Exception):
    pass


# -- parser ---------------------------------------------------------------------------------------

class _Parser:
    def __init__(self, expr: str):
        toks = tokenize(expr)
        if any(k == "other" for k, _ in toks):
            raise ParseError(f"unsupported character in {expr!r}")
        self.toks = toks
        self.i = 0

    def peek(self, k: int = 0) -> tuple[str, str] | None:
        j = self.i + k
        return self.toks[j] if j < len(self.toks) else None

    def take(self) -> tuple[str, str]:
        t = self.peek()
        if t is None:
            raise ParseError("unexpected end of expression")
        self.i += 1
        return t

    def expect(self, val: str) -> None:
        t = self.take()
        if t[1] != val:
            raise ParseError(f"expected {val!r}, got {t[1]!r}")

    def at(self, val: str, k: int = 0) -> bool:
        t = self.peek(k)
        return t is not None and t[0] == "op" and t[1] == val

    def parse(self) -> tuple:
        node = self.ternary()
        if self.peek() is not None:
            raise ParseError(f"unexpected {self.peek()[1]!r}")
        return node

    def ternary(self) -> tuple:
        cond = self.binary(1)
        if self.at("?"):
            self.take()
            a = self.ternary()
            self.expect(":")
            b = self.ternary()
            return ("?:", cond, a, b)
        return cond

    def binop(self) -> tuple[str, int] | None:
        """The binary operator at the cursor and how many tokens it spans."""
        t = self.peek()
        if t is None or t[0] != "op":
            return None
        v = t[1]
        if v == "~" and self.at("^", 1):
            return "~^", 2
        if v == "^" and self.at("~", 1):
            return "~^", 2
        if v in ("<<", ">>") and self.at(v[0], 1):
            return v + v[0], 2
        if v in BIN_PREC:
            return v, 1
        return None

    def binary(self, min_prec: int) -> tuple:
        left = self.unary()
        while True:
            op = self.binop()
            if op is None or BIN_PREC[op[0]] < min_prec:
                return left
            name, n = op
            self.i += n
            # ** is right-associative; the others are left-associative.
            right = self.binary(BIN_PREC[name] + (0 if name == "**" else 1))
            left = ("bin", name, left, right)

    def unary(self) -> tuple:
        t = self.peek()
        if t is not None and t[0] == "op" and t[1] in ("!", "~", "-", "+", "&", "|", "^"):
            self.take()
            return ("un", t[1], self.unary())
        return self.postfix(self.primary())

    def postfix(self, node: tuple) -> tuple:
        while self.at("["):
            self.take()
            hi = self.ternary()
            if self.at(":"):
                self.take()
                node = ("sel", node, hi, ":", self.ternary())
            elif (self.at("+") or self.at("-")) and self.at(":", 1):
                op = self.take()[1] + self.take()[1]
                node = ("sel", node, hi, op, self.ternary())
            else:
                node = ("sel", node, hi, None, None)
            self.expect("]")
        return node

    def primary(self) -> tuple:
        k, v = self.take()
        if k == "op" and v == "(":
            node = self.ternary()
            self.expect(")")
            return node
        if k == "op" and v == "{":
            first = self.ternary()
            if self.at("{"):                    # replication {n{...}}
                self.take()
                parts = [self.ternary()]
                while self.at(","):
                    self.take()
                    parts.append(self.ternary())
                self.expect("}")
                self.expect("}")
                return ("rep", first, tuple(parts))
            parts = [first]
            while self.at(","):
                self.take()
                parts.append(self.ternary())
            self.expect("}")
            return ("cat", tuple(parts))
        if k in ("id", "escaped"):
            name = v
            while self.at(":") and self.at(":", 1):     # package scope pkg::NAME
                self.take()
                self.take()
                name += "::" + self.take()[1]
            if self.at("("):
                self.take()
                args = [] if self.at(")") else [self.ternary()]
                while self.at(","):
                    self.take()
                    args.append(self.ternary())
                self.expect(")")
                return ("call", name, tuple(args))
            return ("id", name)
        if k in ("based", "unbased", "num"):
            return _literal(k, v)
        raise ParseError(f"unexpected {v!r}")


def _literal(kind: str, text: str) -> tuple:
    t = text.replace("_", "").lower()
    if kind == "num":
        return ("num", int(t), None, False)
    if kind == "unbased":
        return ("num", 0, None, False) if t == "'0" else ("lit", t)
    m = re.fullmatch(r"(\d*)'(s?)([bodh])([0-9a-fxz?]+)", t)
    if not m:
        return ("lit", t)
    width = int(m.group(1)) if m.group(1) else None
    digits = m.group(4)
    if re.search(r"[xz?]", digits):
        return ("lit", t)
    value = int(digits, {"b": 2, "o": 8, "d": 10, "h": 16}[m.group(3)])
    if width is not None:
        value &= (1 << width) - 1
    return ("num", value, width, bool(m.group(2)))


def parse(expr: str) -> tuple:
    return _Parser(str(expr)).parse()


# -- canonical text of a sub-expression (an atom) -----------------------------------------------------

def _flatten(node: tuple, op: str) -> list[tuple]:
    if node[0] == "bin" and node[1] == op:
        return _flatten(node[2], op) + _flatten(node[3], op)
    return [node]


def canon(node: tuple, raw_literals: bool = False) -> str:
    kind = node[0]
    if kind == "id":
        return node[1]
    if kind == "num":
        _, value, width, signed = node
        if raw_literals:
            return f"{width or ''}'{'s' if signed else ''}d{value}"
        return str(value)
    if kind == "lit":
        return node[1]
    if kind == "sel":
        _, base, a, op, b = node
        inner = canon(a, raw_literals) + ("" if op is None else op + canon(b, raw_literals))
        return f"{canon(base, raw_literals)}[{inner}]"
    if kind == "call":
        return f"{node[1]}(" + ",".join(canon(a, raw_literals) for a in node[2]) + ")"
    if kind == "cat":
        return "{" + ",".join(canon(a, raw_literals) for a in node[1]) + "}"
    if kind == "rep":
        return "{" + canon(node[1], raw_literals) + "{" + ",".join(canon(a, raw_literals) for a in node[2]) + "}}"
    if kind == "un":
        return node[1] + canon(node[2], raw_literals)
    if kind == "?:":
        return "(" + "?".join((canon(node[1], raw_literals), canon(node[2], raw_literals))) + ":" \
            + canon(node[3], raw_literals) + ")"
    if kind == "bin":
        op, a, b = node[1], node[2], node[3]
        if op in (">", ">="):
            op, a, b = ("<" if op == ">" else "<="), b, a
        if op in ASSOC:
            parts = [canon(x, raw_literals) for x in _flatten(node, op)]
            return "(" + op.join(sorted(parts)) + ")"
        if op in COMMUTATIVE:
            return "(" + op.join(sorted((canon(a, raw_literals), canon(b, raw_literals)))) + ")"
        return "(" + canon(a, raw_literals) + op + canon(b, raw_literals) + ")"
    raise ParseError(f"unknown node {kind}")


# -- boolean structure -------------------------------------------------------------------------------

def _width(node: tuple, ports: dict[str, dict[str, Any]]) -> int | None:
    kind = node[0]
    if kind == "num":
        return node[2]
    if kind == "id":
        w = (ports.get(node[1]) or {}).get("width")
        return w if isinstance(w, int) else None
    if kind == "sel":
        _, _base, a, op, b = node
        if op is None:          # one bit of a known vector port (not an unpacked array)
            base = node[1]
            known = base[0] == "id" and base[1] in ports and not ports[base[1]].get("unpacked_dims")
            return 1 if known else None
        if op == ":" and a[0] == "num" and b[0] == "num":
            return abs(a[1] - b[1]) + 1
        if op in ("+:", "-:") and b[0] == "num":
            return b[1]
        return None
    if kind == "un":
        if node[1] in ("!", "&", "|", "^"):
            return 1
        return _width(node[2], ports) if node[1] == "~" else None
    if kind == "bin":
        if node[1] in ("&&", "||", "==", "!=", "===", "!==", "<", "<=", ">", ">="):
            return 1
        if node[1] in ("&", "|", "^", "~^"):
            wa, wb = _width(node[2], ports), _width(node[3], ports)
            return wa if wa is not None and wa == wb else None
        return None
    if kind == "call":
        if node[1] in ONE_BIT_FUNCS:
            return 1
        if node[1] == "prev" and node[2]:
            return _width(node[2][0], ports)
        return None
    if kind == "?:":
        wa, wb = _width(node[2], ports), _width(node[3], ports)
        return wa if wa is not None and wa == wb else None
    return None


def _is_num(node: tuple, value: int) -> bool:
    return node[0] == "num" and node[1] == value


# Formulas: ("var", atom) | ("const", bool) | ("not", f) | ("and", fs) | ("or", fs) | ("xor", fs)
TRUE = ("const", True)
FALSE = ("const", False)


def _not(f: tuple) -> tuple:
    if f[0] == "const":
        return FALSE if f[1] else TRUE
    if f[0] == "not":
        return f[1]
    return ("not", f)


def _and(*fs: tuple) -> tuple:
    if any(f == FALSE for f in fs):
        return FALSE
    fs = tuple(f for f in fs if f != TRUE)
    if not fs:
        return TRUE
    return fs[0] if len(fs) == 1 else ("and", fs)


def _or(*fs: tuple) -> tuple:
    if any(f == TRUE for f in fs):
        return TRUE
    fs = tuple(f for f in fs if f != FALSE)
    if not fs:
        return FALSE
    return fs[0] if len(fs) == 1 else ("or", fs)


def _xor(*fs: tuple) -> tuple:
    """Parity of the operands as one flat node (never expanded to and/or: that doubles
    the formula per operand)."""
    neg = False
    out: list[tuple] = []
    for f in fs:
        if f[0] == "not":               # !a ^ b  is  !(a ^ b)
            neg, f = not neg, f[1]
        if f[0] == "const":
            neg ^= bool(f[1])
        elif f[0] == "xor":
            out.extend(f[1])
        else:
            out.append(f)
    odd: dict[tuple, int] = {}          # a ^ a  is  0 (atoms only: cheap to compare)
    rest: list[tuple] = []
    for f in out:
        if f[0] == "var":
            odd[f] = odd.get(f, 0) ^ 1
        else:
            rest.append(f)
    out = [f for f, n in odd.items() if n] + rest
    r = FALSE if not out else out[0] if len(out) == 1 else ("xor", tuple(out))
    return _not(r) if neg else r


class _Booleanizer:
    def __init__(self, ports: dict[str, dict[str, Any]], raw_literals: bool):
        self.ports = ports
        self.raw = raw_literals

    def atom(self, node: tuple) -> tuple:
        if node[0] == "num":
            return ("const", node[1] != 0)
        return ("var", canon(node, self.raw))

    def one_bit(self, node: tuple) -> bool:
        return _width(node, self.ports) == 1

    def f(self, node: tuple) -> tuple:
        """The truth value of `node` (non-zero is true), as a formula."""
        kind = node[0]
        if kind == "un" and node[1] == "!":
            return _not(self.f(node[2]))
        if kind == "un" and node[1] == "~" and self.one_bit(node[2]):
            return _not(self.f(node[2]))
        if kind == "?:":
            c = self.f(node[1])
            return _or(_and(c, self.f(node[2])), _and(_not(c), self.f(node[3])))
        if kind == "bin":
            op, a, b = node[1], node[2], node[3]
            if op == "&&":
                return _and(self.f(a), self.f(b))
            if op == "||":
                return _or(self.f(a), self.f(b))
            bits = self.one_bit(a) and self.one_bit(b)
            if op == "&" and bits:
                return _and(self.f(a), self.f(b))
            if op == "|" and bits:
                return _or(self.f(a), self.f(b))
            if op == "^" and bits:
                return _xor(self.f(a), self.f(b))
            if op in ("==", "!=", "~^"):
                eq = op != "!="
                if op == "~^" and not bits:
                    return self.atom(node)
                for x, y in ((a, b), (b, a)):
                    if _is_num(y, 0):                       # x == 0  is  !x
                        g = self.f(x)
                        return _not(g) if eq else g
                    if _is_num(y, 1) and self.one_bit(x):   # 1-bit x == 1  is  x
                        g = self.f(x)
                        return g if eq else _not(g)
                if bits:                                    # 1-bit a == b
                    x = _xor(self.f(a), self.f(b))
                    return _not(x) if eq else x
            return self.atom(node)
        return self.atom(node)


# -- truth tables (bit-parallel) ------------------------------------------------------------------------

def _walk(*roots: tuple) -> list[tuple]:
    """Every distinct node reachable from the roots, children before parents (each
    shared node once; iterative, so deep formulas do not hit the recursion limit)."""
    seen: set[int] = set()
    order: list[tuple] = []
    stack: list[tuple[tuple, bool]] = [(r, False) for r in reversed(roots)]
    while stack:
        f, done = stack.pop()
        if done:
            order.append(f)
            continue
        if id(f) in seen:
            continue
        seen.add(id(f))
        stack.append((f, True))
        kids = (f[1],) if f[0] == "not" else f[1] if f[0] in ("and", "or", "xor") else ()
        stack.extend((g, False) for g in kids if id(g) not in seen)
    return order


def _atoms(f: tuple, out: set[str]) -> set[str]:
    out.update(g[1] for g in _walk(f) if g[0] == "var")
    return out


def _pattern(i: int, n: int) -> int:
    """Truth table of variable i over n variables (bit k = value in row k)."""
    period = 1 << (i + 1)
    p = ((1 << (1 << i)) - 1) << (1 << i)
    size = period
    total = 1 << n
    while size < total:
        p |= p << size
        size <<= 1
    return p


def _tables(nodes: list[tuple], var: dict[str, int], mask: int) -> dict[int, int]:
    """Truth table of every node (children first), keyed by id(node)."""
    t: dict[int, int] = {}
    for f in nodes:
        k = f[0]
        if k == "const":
            r = mask if f[1] else 0
        elif k == "var":
            r = var[f[1]]
        elif k == "not":
            r = mask & ~t[id(f[1])]
        elif k == "and":
            r = mask
            for g in f[1]:
                r &= t[id(g)]
        elif k == "or":
            r = 0
            for g in f[1]:
                r |= t[id(g)]
        else:
            r = 0
            for g in f[1]:
                r ^= t[id(g)]
        t[id(f)] = r
    return t


def _keys(nodes: list[tuple]) -> dict[int, int]:
    """Canonical structure of every node (children first) as a small integer: equal keys
    mean the same formula up to the order of and/or/xor operands."""
    intern: dict[tuple, int] = {}
    key: dict[int, int] = {}
    for f in nodes:
        k = f[0]
        if k in ("var", "const"):
            sig: tuple = f
        elif k == "not":
            sig = ("not", key[id(f[1])])
        else:
            sig = (k, tuple(sorted(key[id(g)] for g in f[1])))
        key[id(f)] = intern.setdefault(sig, len(intern))
    return key


def _compare(fa: tuple, fb: tuple) -> tuple[bool, bool]:
    """(a implies b, b implies a)."""
    nodes = _walk(fa, fb)
    names = sorted({f[1] for f in nodes if f[0] == "var"})
    n = len(names)
    if n > MAX_ATOMS or len(nodes) << n > MAX_TABLE_BITS:
        key = _keys(nodes)
        same = key[id(fa)] == key[id(fb)]
        return same, same
    mask = (1 << (1 << n)) - 1
    var = {name: _pattern(i, n) for i, name in enumerate(names)}
    t = _tables(nodes, var, mask)
    ta, tb = t[id(fa)], t[id(fb)]
    return (ta & ~tb & mask) == 0, (tb & ~ta & mask) == 0


# -- conditions and claims --------------------------------------------------------------------------------

@dataclass
class Condition:
    """A boolean condition, comparable by meaning (or by text if it cannot be parsed)."""
    formula: tuple | None
    text: str

    def same(self, other: "Condition") -> bool:
        if self.formula is None or other.formula is None:
            return self.text == other.text
        a, b = _compare(self.formula, other.formula)
        return a and b

    def implies(self, other: "Condition") -> bool:
        if self.formula is None or other.formula is None:
            return self.text == other.text
        return _compare(self.formula, other.formula)[0]


def _children(node: tuple) -> list[tuple]:
    out: list[tuple] = []
    for x in node[1:]:
        if isinstance(x, tuple) and x and isinstance(x[0], str):
            out.append(x)
        elif isinstance(x, tuple):
            out += [y for y in x if isinstance(y, tuple)]
    return out


def _signed_ids(node: tuple, ports: dict[str, dict[str, Any]]) -> bool:
    if node[0] == "id":
        return bool((ports.get(node[1]) or {}).get("signed"))
    return any(_signed_ids(x, ports) for x in _children(node))


def condition(*parts: Any, ports: dict[str, dict[str, Any]] | None = None,
              combine: str = "and") -> Condition:
    """The conjunction (or `!a || b` implication with combine="implies") of the given
    expressions; empty parts are ignored."""
    ports = ports or {}
    texts = [str(p).strip() for p in parts if p is not None and str(p).strip()]
    raw = "&&".join(re.sub(r"\s+", "", t) for t in texts) if combine == "and" else \
        "->".join(re.sub(r"\s+", "", t) for t in texts)
    try:
        nodes = [parse(t) for t in texts]
    except ParseError:
        return Condition(None, raw)
    raw_literals = any(_signed_ids(n, ports) for n in nodes)
    b = _Booleanizer(ports, raw_literals)
    fs = [b.f(n) for n in nodes]
    if not fs:
        return Condition(TRUE, raw)
    if combine == "implies":         # parts = (guard, consequent)
        if len(fs) == 1:
            return Condition(fs[0], raw)
        return Condition(_or(_not(fs[0]), fs[1]), raw)
    return Condition(fs[0] if len(fs) == 1 else _and(*fs), raw)


@dataclass
class Claim:
    """What a property checks, independent of how it is written."""
    key: tuple
    conditions: list[Condition] = field(default_factory=list)

    def same(self, other: "Claim") -> bool:
        return self.key == other.key and len(self.conditions) == len(other.conditions) and all(
            a.same(b) for a, b in zip(self.conditions, other.conditions))


def _disable(prop: dict[str, Any]) -> bool:
    if prop.get("kind") == "reset_value":
        return False
    return bool(prop.get("disable_reset", True))


def claim(prop: dict[str, Any], ports: dict[str, dict[str, Any]] | None = None,
          default_clock: str | None = None, default_reset: str | None = None) -> Claim | None:
    """The claim of a contract or analysis property, or None for an unknown kind."""
    role = str(prop.get("role") or "")
    kind = str(prop.get("kind") or "")
    clock = str(prop.get("domain") or prop.get("clock") or "")
    if default_clock and clock == default_clock:
        clock = ""
    reset = str(prop.get("reset") or "")
    if default_reset and reset == default_reset:
        reset = ""
    base = (role, clock, reset, _disable(prop))
    when = prop.get("when")
    if kind in ("always", "reset_value"):
        return Claim(base + (kind,), [condition(when, prop.get("expr"), ports=ports, combine="implies")])
    if kind == "cover":
        # `window`: an auto activation cover that needs the trace to run that many
        # cycles past the condition (never equal to a plain one-cycle cover).
        return Claim(base + ("cover", int(prop.get("window") or 0)),
                     [condition(when, prop.get("expr"), ports=ports)])
    if kind in ("next", "response"):
        lo, hi = (1, 1) if kind == "next" else (prop.get("min_delay"), prop.get("max_delay"))
        resp = prop.get("expr") if kind == "next" else prop.get("response")
        rdom = tuple(str(prop.get(k) or "") for k in ("response_domain", "response_clock", "response_reset"))
        return Claim(base + ("response", lo, hi, rdom),
                     [condition(when, prop.get("trigger"), ports=ports), condition(resp, ports=ports)])
    if kind == "stability":
        sig = condition(prop.get("signal"), ports=ports)
        try:
            sig_text = canon(parse(str(prop.get("signal") or "")))
        except ParseError:
            sig_text = sig.text
        return Claim(base + ("stability", sig_text, prop.get("cycles")),
                     [condition(when, prop.get("trigger"), ports=ports)])
    return None


def duplicates(props: list[dict[str, Any]], ports: dict[str, dict[str, Any]] | None = None,
               default_clock: str | None = None, default_reset: str | None = None,
               deadline: float | None = None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(duplicate, first property with the same claim) pairs, in input order.

    `deadline` (a time.monotonic() value): raise CompareBudget once it has passed."""
    seen: list[tuple[Claim, dict[str, Any]]] = []
    out: list[tuple[dict[str, Any], dict[str, Any]]] = []

    def same(cq: Claim, c: Claim) -> bool:
        if deadline is not None and time.monotonic() > deadline:
            raise CompareBudget()
        return cq.same(c)

    for p in props:
        c = claim(p, ports, default_clock, default_reset)
        if c is None:
            continue
        hit = next((q for cq, q in seen if same(cq, c)), None)
        if hit is not None:
            out.append((p, hit))
        else:
            seen.append((c, p))
    return out


def _is_one(node: tuple) -> bool:
    return node[0] == "num" and node[1] == 1


def implication_shaped(*parts: Any) -> bool:
    """Whether a cover condition is written as an implication (`!a || b`, `a ? b : 1'b1`).

    Such a cover is reached whenever `a` is false, so it says nothing about `b`. The check
    is on the written form of each top-level conjunct: a disjunction with a `!` member, or
    a conditional with a constant-true branch. (`(x == 0) || y` is a plain disjunction.)
    """
    for text in (str(p).strip() for p in parts if p is not None and str(p).strip()):
        try:
            tree = parse(text)
        except ParseError:
            continue
        for conj in _flatten(tree, "&&"):
            if conj[0] == "bin" and conj[1] == "||" and any(
                    m[0] == "un" and m[1] == "!" for m in _flatten(conj, "||")):
                return True
            if conj[0] == "?:" and (_is_one(conj[2]) or _is_one(conj[3])):
                return True
    return False
