"""Contract validation: schema, traceability, scope, expressions.

This is the gate that keeps the LLM honest.  It refuses a contract that:
  * invents a requirement, feature or signal;
  * quotes evidence that is not in the spec;
  * leaves a requirement without a disposition;
  * uses temporal SVA syntax instead of the small, portable expression language;
  * proves a different parameter configuration than the one that was rendered.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    normalize_text,
    project_root,
    read_json,
    resolve_path,
    sha256_file,
    sha256_paths,
    source_files,
    words,
)
from fv_design import const_eval

FUNCS = {"prev", "rose", "fell", "stable", "onehot", "onehot0"}
HISTORY_FUNCS = {"prev", "rose", "fell", "stable"}
DISPOSITIONS = {"formalized", "partially_formalized", "assumption",
                "not_formalizable", "out_of_scope"}
KINDS = {"always", "next", "response", "stability", "reset_value", "cover"}
ROLES = {"assert", "assume", "cover"}
OBLIGATIONS = {"safety", "reachability", "bounded_response", "environment",
               "structural", "liveness"}
REQUIREMENT_OWNERS = {"dut", "environment", "both", "none"}
PROPERTY_OWNERS = {"dut", "environment", "verification"}
DELAY_SOURCES = {"spec", "interface", "project", "engineering_decision"}

DESIGN_KEYS = {"name", "top", "clock", "reset", "clocks", "resets", "parameters", "notes"}
CLOCK_KEYS = {"name", "signal", "edge", "domain", "source", "divide_by", "related_to"}
RESET_KEYS = {"name", "signal", "active", "kind", "cycles", "domain", "clock", "release_after"}
REQUIREMENT_KEYS = {"id", "feature", "disposition", "reason", "limitations",
                    "evidence", "properties", "owner", "obligations", "notes"}
EVIDENCE_KEYS = {"section", "quote", "source_sha256", "source_lines"}
PROPERTY_KEYS = {
    "id", "req", "feature", "title", "kind", "role", "when", "expr",
    "trigger", "response", "min_delay", "max_delay", "signal", "cycles",
    "disable_reset", "depth", "severity", "tags", "evidence", "notes",
    "obligation", "owner", "intent", "proof", "configurations",
    "delay_source", "induction_helpers", "limitations",
    "clock", "reset", "domain", "spec_sva_id",
    "response_domain", "response_clock", "response_reset",
}
INTENT_KEYS = {"type", "owner", "sampling", "reset_policy", "antecedent",
               "consequent", "delay", "bound_source", "bound_justification"}
PROOF_KEYS = {"method", "helpers", "soundness", "backend", "notes"}
MODEL_KEYS = {"name", "width", "domain", "clock", "reset", "reset_value", "next",
              "description", "evidence", "notes"}
MODEL_NAME_RE = re.compile(r"^m_[a-z0-9_]+$")
MODEL_MAX_WIDTH = 1024
SCOPE_KEYS = {"configuration", "configurations", "proven", "not_proven",
              "reset_plan", "exclusions", "notes"}

TOKEN_RE = re.compile(
    r"""
      (?P<ws>\s+)
    | (?P<escaped>\\[^\s]+)
    | (?P<based>\d*'[sS]?[bBoOdDhH][0-9a-fA-FxXzZ?_]+)
    | (?P<unbased>'[01xXzZ])
    | (?P<num>\d[\d_]*)
    | (?P<id>[A-Za-z_][A-Za-z0-9_$]*)
    | (?P<op>===|!==|==|!=|<=|>=|&&|\|\||<<|>>|\*\*|[-+*/%&|^~!<>?:(),\[\]{}])
    | (?P<other>.)
    """,
    re.X,
)

SIMPLE_ARG_RE = re.compile(r"^(\\?[A-Za-z_][A-Za-z0-9_$]*)((?:\s*\[[^\]]+\])*)$")
SELECT_RE = re.compile(r"\[([^\]]+)\]")


@dataclass
class Issue:
    code: str
    where: str
    message: str

    def __str__(self) -> str:
        return f"{self.code} [{self.where}]: {self.message}"


@dataclass
class Validation:
    errors: list[Issue] = field(default_factory=list)
    warnings: list[Issue] = field(default_factory=list)
    stats: dict[str, Any] = field(default_factory=dict)
    infos: list[Issue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def error(self, code: str, where: str, message: str) -> None:
        self.errors.append(Issue(code, where, message))

    def warn(self, code: str, where: str, message: str) -> None:
        self.warnings.append(Issue(code, where, message))

    def info(self, code: str, where: str, message: str) -> None:
        """Informational note for reports (never blocks)."""
        self.infos.append(Issue(code, where, message))


def tokenize(expr: str) -> list[tuple[str, str]]:
    out = []
    for m in TOKEN_RE.finditer(expr):
        kind = m.lastgroup
        val = m.group(0)
        if kind == "ws":
            continue
        out.append((kind, val))
    return out


def _check_keys(obj: dict[str, Any], allowed: set[str], where: str,
                result: Validation, label: str) -> None:
    """Reject unknown keys instead of silently ignoring a typo or a new obligation."""
    for key in obj:
        if key not in allowed:
            result.error("SCHEMA_KEY", where,
                         f"unknown {label} key {key!r}; allowed keys are "
                         + ", ".join(sorted(allowed)))


def _norm_expr(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "")).lower()


def _is_tautology_expr(expr: str) -> bool:
    n = _norm_expr(expr)
    if n in {"1", "1'b1", "true"}:
        return True
    # trivial equalities like x==x
    m = re.fullmatch(r"(.+)==\1", n)
    return bool(m)


def property_obligation(prop: dict[str, Any]) -> str:
    """Independent verification obligation inferred from role/kind.

    Declared metadata must match this derivation; it is never trusted as an
    override.  This prevents a DUT assertion from being mislabeled as an
    environment/reachability obligation.
    """
    role = str(prop.get("role") or "")
    kind = str(prop.get("kind") or "")
    if role == "assume":
        return "environment"
    if role == "cover" or kind == "cover":
        return "reachability"
    if kind == "response":
        return "bounded_response"
    if kind in ("always", "next", "stability", "reset_value"):
        return "safety"
    return "unknown"


def property_owner(prop: dict[str, Any]) -> str:
    """Independent owner inferred from role. Declared owner must match."""
    role = str(prop.get("role") or "")
    return "environment" if role == "assume" else (
        "verification" if role == "cover" else "dut")


_LINE_RANGE_RE = re.compile(r"L?(\d+)(?:\s*[-\u2013]\s*L?(\d+))?", re.I)


def _line_range(text: Any) -> tuple[int, int] | None:
    """Parse ``L12``, ``L12-L18``, ``12-18``, ``12``, ``[12, 18]`` (1-based, inclusive)."""
    if isinstance(text, bool):
        return None
    if isinstance(text, int):
        return (text, text) if text > 0 else None
    if isinstance(text, (list, tuple)) and 1 <= len(text) <= 2 and all(
            isinstance(x, int) and not isinstance(x, bool) for x in text):
        a, b = int(text[0]), int(text[-1])
        if a <= 0 or b <= 0:
            return None
        return (min(a, b), max(a, b))
    m = _LINE_RANGE_RE.fullmatch(str(text or "").strip())
    if not m:
        return None
    start = int(m.group(1))
    end = int(m.group(2) or m.group(1))
    if start <= 0 or end <= 0:
        return None
    return (min(start, end), max(start, end))


def _heading_key(text: str) -> str:
    """Heading text compared for exact equality.

    Whitespace, case, Markdown emphasis/backticks, closing ``#`` markers and a
    dot after a leading section number (``6. Notes`` == ``6 Notes``) are
    ignored; nothing else is.
    """
    t = normalize_text(re.sub(r"\s+#+\s*$", "", str(text or "").strip()))
    t = re.sub(r"^(\d+(?:\.\d+)*)\.(?=\s)", r"\1", t)
    return t


def _strip_number(key: str) -> str:
    return re.sub(r"^\d+(?:\.\d+)*\.?\s+", "", key)


def _section_span(spec_text: str, section: str) -> tuple[int, int, bool]:
    """Line span [start, end) for an evidence section.

    A section is either an explicit line range (``L12`` or ``L12-L18``) or a
    Markdown heading.  A heading matches only when its normalized text is
    *equal* to the section (or, when the section omits the heading number,
    equal to exactly one heading's text without its number) -- never a
    substring, so a document title cannot widen the span to the whole spec.
    Headings extend to the next heading of the same or a higher level.  A
    section that cannot be located returns ``(0, 0, False)``: the caller must
    not silently fall back to the whole document.
    """
    text = str(section or "").strip()
    lines = spec_text.splitlines()
    rng = _line_range(text)
    if rng:
        start, end = rng
        if start > len(lines):
            return 0, 0, False
        return start - 1, min(end, len(lines)), True
    if not text:
        return 0, 0, False
    needle = _heading_key(text)
    if not needle:
        return 0, 0, False
    heading_re = re.compile(r"^(#{1,6})\s+(.*)$")
    headings: list[tuple[int, int, str]] = []
    for i, line in enumerate(lines):
        hm = heading_re.match(line.strip())
        if hm:
            headings.append((i, len(hm.group(1)), _heading_key(hm.group(2))))
    hits = [h for h in headings if h[2] == needle]
    number = re.fullmatch(r"(?:§\s*)?(\d+(?:\.\d+)+|\d+\.)", needle)
    if not hits and number:
        # A bare section number ("5.1", "6."): exact number match only.
        want = number.group(1).rstrip(".")
        hits = [h for h in headings
                if re.match(r"^(\d+(?:\.\d+)*)(?=\s|$)", h[2])
                and re.match(r"^(\d+(?:\.\d+)*)", h[2]).group(1) == want]
        if len(hits) != 1:
            return 0, 0, False
    if not hits and needle == _strip_number(needle):
        hits = [h for h in headings if _strip_number(h[2]) == needle]
        if len(hits) != 1:
            return 0, 0, False
    if not hits:
        return 0, 0, False
    i, level, _key = hits[0]
    end = len(lines)
    for j, lvl, _k in headings:
        if j > i and lvl <= level:
            end = j
            break
    return i, end, True


def _balance(expr: str, result: Validation, where: str) -> None:
    stack: list[str] = []
    pairs = {")": "(", "]": "[", "}": "{"}
    for kind, val in tokenize(expr):
        if val in "([{":
            stack.append(val)
        elif val in ")]}":
            if not stack or stack.pop() != pairs[val]:
                result.error("EXPR_BALANCE", where, f"unbalanced '{val}' in {expr!r}")
                return
    if stack:
        result.error("EXPR_BALANCE", where, f"unclosed '{stack[-1]}' in {expr!r}")


CALL_RE = re.compile(r"(?<![A-Za-z0-9_$])([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def find_calls(expr: str) -> list[tuple[str, str, int, int]]:
    """Every portable `func(...)` call: (name, raw argument, start, end).

    The identifier boundary is important: after an SVA rewrite, ``$rose(x)``
    contains the text ``rose(``.  Without the boundary check, ``map_calls``
    would rewrite its own output forever.
    """
    out: list[tuple[str, str, int, int]] = []
    for m in CALL_RE.finditer(expr):
        name = m.group(1)
        if name not in FUNCS:
            continue
        ident_start = m.start()
        paren = m.end() - 1
        depth = 1
        j = paren + 1
        while j < len(expr) and depth:
            if expr[j] == "(":
                depth += 1
            elif expr[j] == ")":
                depth -= 1
            j += 1
        if depth:
            continue
        out.append((name, expr[paren + 1:j - 1], ident_start, j))
    return out


def map_calls(expr: str, mapper) -> str:
    """Replace function calls, innermost/right-most first, with mapper(name, raw_arg, mapped_arg)."""
    calls = find_calls(expr)
    if not calls:
        return expr
    # Replace the right-most call first (an inner call always starts after its
    # enclosing call), then re-scan the whole expression so offsets of the
    # remaining calls are recomputed after the replacement changed lengths.
    name, arg, start, end = max(calls, key=lambda c: c[2])
    mapped_arg = map_calls(arg, mapper)
    replacement = mapper(name, arg, mapped_arg)
    return map_calls(expr[:start] + replacement + expr[end:], mapper)


def expr_identifiers(expr: str) -> list[str]:
    out = []
    for kind, val in tokenize(expr):
        if kind in ("id", "escaped"):
            out.append(val)
    return out


def _dim_bounds(dim: str, env: dict[str, int]) -> tuple[int, int] | None:
    body = str(dim).strip()
    if not (body.startswith("[") and body.endswith("]")):
        return None
    body = body[1:-1]
    if ":" not in body:
        return None
    msb_s, lsb_s = body.split(":", 1)
    msb = const_eval(msb_s, env)
    lsb = const_eval(lsb_s, env)
    if msb is None or lsb is None:
        return None
    return min(msb, lsb), max(msb, lsb)


def _dim_width(dim: str, env: dict[str, int]) -> int | None:
    bounds = _dim_bounds(dim, env)
    return (bounds[1] - bounds[0] + 1) if bounds else None


def arg_type(arg: str, interface: dict[str, Any], result: Validation,
             where: str) -> dict[str, Any] | None:
    """Type of a history-function argument (full signal or constant slice)."""
    arg = arg.strip()
    m = SIMPLE_ARG_RE.match(arg)
    if not m:
        result.error("EXPR_ARG", where,
                     f"history function argument must be a signal or a slice, got {arg!r}")
        return None
    name, selectors_text = m.group(1), m.group(2)
    ports = {p["name"]: p for p in interface.get("ports") or []}
    port = ports.get(name)
    if not port:
        result.error("EXPR_SIGNAL", where, f"unknown signal {name!r}")
        return None
    selectors = SELECT_RE.findall(selectors_text)
    dims = list(port.get("dims") or [])
    env = {}
    env.update(interface.get("parameters") or {})
    env.update(interface.get("localparams") or {})
    d = 0
    for sel in selectors:
        if d >= len(dims):
            result.error("EXPR_SLICE", where, f"too many indices for {name!r}: {arg!r}")
            return None
        if ":" in sel:
            # Part-select of the current packed dimension.  The selected slice
            # remains packed, and later dimensions keep their own widths.
            msb_s, lsb_s = sel.split(":", 1)
            msb, lsb = const_eval(msb_s, env), const_eval(lsb_s, env)
            if msb is None or lsb is None:
                result.error("EXPR_SLICE", where,
                             f"part-select bounds must be constant: {arg!r}")
                return None
            bounds = _dim_bounds(dims[d], env)
            if bounds and not (bounds[0] <= min(msb, lsb) <= max(msb, lsb) <= bounds[1]):
                result.error("EXPR_RANGE", where,
                             f"part-select {sel} is outside the declared range "
                             f"{dims[d]} of {name!r}")
                return None
            width = abs(msb - lsb) + 1
            remaining = dims[d + 1:]
            for dim in remaining:
                part = _dim_width(dim, env)
                if part is None:
                    result.error("EXPR_SLICE", where,
                                 f"cannot resolve dimension {dim} of {name!r}")
                    return None
                width *= part
            return {"name": name, "arg": arg, "dims": remaining, "width": width,
                    "signed": bool(port.get("signed")),
                    "key": re.sub(r"\s+", "", arg)}
        bounds = _dim_bounds(dims[d], env)
        idx = const_eval(sel, env)
        if bounds and idx is not None and not (bounds[0] <= idx <= bounds[1]):
            result.error("EXPR_RANGE", where,
                         f"index {sel} is outside the declared range {dims[d]} of {name!r}")
            return None
        d += 1
    remaining = dims[d:]
    width = 1
    for dim in remaining:
        part = _dim_width(dim, env)
        if part is None:
            # An unresolved dimension is only safe when the port has a single
            # packed dimension and Yosys supplied its flat width.
            if len(remaining) == 1 and d == 0:
                width = int(port.get("width") or 1)
                continue
            result.error("EXPR_SLICE", where, f"cannot resolve dimension {dim} of {name!r}")
            return None
        width *= part
    return {"name": name, "arg": arg, "dims": remaining, "width": width,
            "signed": bool(port.get("signed")),
            "key": re.sub(r"\s+", "", arg)}


SELECTED_IDENT_RE = re.compile(
    r"(?<![A-Za-z0-9_$])([A-Za-z_][A-Za-z0-9_$]*)\s*((?:\[[^\]]+\])+)(?!\s*\()")


def _check_selectors(expr: str, interface: dict[str, Any], result: Validation,
                     where: str) -> None:
    """Validate index/part-select bounds and packed-dimension use outside history calls."""
    seen: set[str] = set()
    for m in SELECTED_IDENT_RE.finditer(expr):
        name = m.group(1)
        if name in FUNCS or name in seen:
            continue
        seen.add(name)
        arg_type(name + m.group(2), interface, result, where)


# SystemVerilog operators spelled as keywords that the backends do not share.
NON_PORTABLE_OPERATORS = {
    "inside": "write the set as equalities, `(x == 2'd0) || (x == 2'd1)`, and a range "
              "`[lo:hi]` as `(x >= lo) && (x <= hi)`",
    "dist": "`dist` is a constraint distribution, not a check; constrain the input with an "
            "assumption over the allowed values instead",
    "matches": "compare the fields with `==` instead",
    # In SVA these are property/sequence operators, and in Verilog gate primitives; they are
    # not boolean operators, so `!(a and b)` or a monitor `assign` built from them is invalid.
    "and": "write the boolean and as `&&`",
    "or": "write the boolean or as `||`",
    "not": "write the boolean negation as `!`",
}


def validate_expr(expr: str, interface: dict[str, Any], result: Validation,
                  where: str, allow_history: bool = True) -> None:
    expr = (expr or "").strip()
    if not expr:
        result.error("EXPR_EMPTY", where, "expression is empty")
        return
    # Raw temporal syntax must not leak in: the contract is a data format, not
    # SVA text.  Check before tokenizing because these markers are built from
    # characters the expression grammar would otherwise accept.
    for marker in ("|->", "|=>", "##"):
        if marker in expr:
            result.error("EXPR_TEMPORAL", where,
                         f"raw temporal operator {marker!r} is not allowed; describe the "
                         "sequence with property kind/role fields and the portable expression subset")
            return
    if re.search(r"\[\s*[*=+-]\s*\d", expr):
        result.error("EXPR_TEMPORAL", where,
                     "SVA repetition syntax is not allowed; use property kind/role fields instead")
        return
    _balance(expr, result, where)
    ports = {p["name"]: p for p in interface.get("ports") or []}
    params = set((interface.get("parameters") or {})) | set((interface.get("localparams") or {}))
    sva_keywords = {
        "always", "property", "assert", "assume", "cover", "sequence", "endmodule", "module",
        "initial", "final", "iff", "throughout", "within", "intersect", "first_match",
        "disable", "posedge", "negedge", "wait", "generate", "endgenerate", "logic", "wire",
        "reg", "input", "output", "assign",
    }
    reported: set[str] = set()
    for kind, val in tokenize(expr):
        if kind == "other":
            result.error("EXPR_TOKEN", where,
                         f"unsupported character {val!r} in {expr!r}; use the portable expression subset")
            return
        if kind == "based" and re.search(r"[xXzZ?]", val):
            result.error("EXPR_X", where, f"x/z literal {val!r} makes a property vacuous")
        if kind == "unbased" and re.search(r"[xXzZ]", val):
            result.error("EXPR_X", where, f"x/z literal {val!r} makes a property vacuous")
        if kind in ("id", "escaped"):
            if val in FUNCS:
                continue
            if val in ports or val in params or val in reported:
                continue
            reported.add(val)
            if val in NON_PORTABLE_OPERATORS:
                result.error("EXPR_OPERATOR", where,
                             f"operator {val!r} is outside the portable expression subset (Yosys "
                             "cannot parse it and the q3aformal P0 profiles reject it); "
                             + NON_PORTABLE_OPERATORS[val])
                continue
            if val.lower() in sva_keywords:
                result.error("EXPR_SVA_KEYWORD", where,
                             f"SVA/HDL keyword {val!r} is not allowed in contract expressions; "
                             "use the portable expression subset and property kind/role fields")
                continue
            # The generated monitors see only the target's ports, so no backend can observe
            # an internal net: q3aformal rejects the name, and Yosys would silently create
            # an undriven implicit net (vacuous or wrong results). Refuse it here.
            result.error("EXPR_INTERNAL_SIGNAL", where,
                         f"{val!r} is not a port or parameter of the target; the checks see only "
                         "the target's ports. Model the state from ports (a spec model), choose "
                         "a target whose ports expose it (a combinational sub-module can be a "
                         "target: omit its clock/reset and it is checked inside its clocked parent), "
                         "or classify the spec point not_observable")
    calls = find_calls(expr)
    for name, arg, _s, _e in calls:
        if name not in FUNCS:
            result.error("EXPR_FUNC", where, f"function {name!r} is not allowed")
            continue
        if name in HISTORY_FUNCS:
            if not allow_history:
                result.error("EXPR_FUNC", where, f"{name}() is not allowed here")
            if not arg.strip():
                result.error("EXPR_ARG", where, f"{name}() needs an argument")
                continue
            nested = [c for c in find_calls(arg) if c[0] in HISTORY_FUNCS]
            if nested:
                result.error("EXPR_NESTED", where,
                             f"{name}() cannot contain another history function")
            info = arg_type(arg, interface, result, where)
            if info and name in ("rose", "fell") and info["width"] != 1:
                result.error("EXPR_WIDTH", where,
                             f"{name}() needs a 1-bit signal, got {info['width']} bits")
        elif name in ("onehot", "onehot0"):
            if not arg.strip():
                result.error("EXPR_ARG", where, f"{name}() needs an argument")
    _check_selectors(expr, interface, result, where)


def _spec_sva_waivers(root: Path) -> dict[str, dict[str, Any]]:
    """Human-approved exceptions for spec-authored SVA that cannot be formalized."""
    path = root / "formal" / "spec" / "spec_sva_waivers.json"
    if not path.is_file():
        return {}
    try:
        data = read_json(path)
    except Exception:
        return {}
    if not isinstance(data, dict) or data.get("approved") is not True:
        return {}
    items = data.get("items") or {}
    out: dict[str, dict[str, Any]] = {}
    if isinstance(items, dict):
        for key, value in items.items():
            if isinstance(value, dict) and len(str(value.get("reason") or "").strip()) >= 20:
                out[str(key)] = value
    return out


def _check_reset_history(prop: dict[str, Any], design: dict[str, Any], r: Validation,
                         where: str) -> None:
    """History of a reset in a check that is disabled during reset.

    The check and its history are sampled only while reset is inactive, so a
    history call on the reset always returns the inactive value: asking for the
    active value (`!prev(rst_n)`, `rose`, `fell`) can never hold (the check ends
    VACUOUS_PASS); asking for the inactive one is constant true.
    """
    active = {str(x.get("signal")): str(x.get("active") or "low")
              for x in [design.get("reset") or {}] + list(design.get("resets") or [])
              if isinstance(x, dict) and x.get("signal")}
    for k in ("when", "trigger", "expr", "response"):
        text = str(prop.get(k) or "")
        never, const = set(), set()
        for name, arg, start, _end in find_calls(text):
            sig = arg.strip()
            if name not in HISTORY_FUNCS or sig not in active:
                continue
            call = f"{name}({sig})"
            if name in ("rose", "fell"):
                never.add(call)
            elif name == "stable":
                const.add(call)
            else:
                negated = text[:start].rstrip().endswith(("!", "~"))
                asks_active = negated if active[sig] == "low" else not negated
                (never if asks_active else const).add(("!" if negated else "") + call)
        if never:
            r.error("PROP_RESET_HISTORY", f"{where}.{k}",
                    ", ".join(sorted(never)) + " can never hold: the check and its history are "
                    "sampled only outside reset, so they never see the reset active (the check "
                    "would end VACUOUS_PASS). For the cycle reset is released use kind `always` "
                    "with this condition in `when` and `disable_reset: false` (history then "
                    "samples reset cycles too; `next` would check one cycle later); for values "
                    "during reset use kind `reset_value`")
        if const:
            r.warn("PROP_RESET_HISTORY_CONST", f"{where}.{k}",
                   ", ".join(sorted(const)) + " is always true here (the check runs only outside "
                   "reset); drop it, or set `disable_reset: false` if reset cycles must count")


def _reset_active(prop: dict[str, Any], design: dict[str, Any]) -> str | None:
    """The reset-active condition a property is disabled by (its own reset or the design's)."""
    resets = [design.get("reset") or {}] + list(design.get("resets") or [])
    want = str(prop.get("reset") or (design.get("reset") or {}).get("signal") or "")
    for x in resets:      # a property names a reset by `name` or by its signal
        if isinstance(x, dict) and want and want in (str(x.get("name") or ""),
                                                     str(x.get("signal") or "")):
            sig = str(x.get("signal") or "")
            if not sig:
                return None
            return sig if str(x.get("active") or "low") == "high" else f"!{sig}"
    return None


def _check_shape(prop: dict[str, Any], design: dict[str, Any], ports: dict[str, Any],
                 env_pure: set[str], r: Validation, where: str) -> None:
    """Property shapes that are legal but check less than they appear to.

    - a cover written as an implication is reached whenever its antecedent is false;
    - a cover over inputs only shows the environment can drive a stimulus, not that the
      design reacts to it;
    - an edge in the consequent of a level trigger needs a new edge per attempt;
    - a condition that requires reset active is never evaluated under `disable iff`.
    """
    from fv_equiv import condition, implication_shaped

    kind, role = str(prop.get("kind") or ""), str(prop.get("role") or "")
    when = str(prop.get("when") or "")
    if role == "cover":
        if implication_shaped(when, prop.get("expr")):
            r.warn("COVER_IMPLICATION_SHAPE", where,
                   "the cover is written as an implication (`!a || b` or `a ? b : 1'b1`), so it "
                   "is reached by any trace where `a` is false and shows nothing about `b`; "
                   "cover the scenario itself, the conjunction `a && b`")
        idents = [i for i in expr_identifiers(when + " " + str(prop.get("expr") or "")) if i in ports]
        drives = [i for i in idents if (ports[i].get("direction") == "input")
                  or (ports[i].get("direction") == "model" and i in env_pure)]
        if idents and len(drives) == len(idents):
            r.warn("COVER_INPUT_ONLY", where,
                   "the cover reads only inputs (" + ", ".join(sorted(set(idents))) + "): it "
                   "shows the assumptions allow the stimulus, not that the design handles it. "
                   "Keep it if that is the purpose, and cover the design's reaction (an output or "
                   "a spec model) in a cover of its own")
    if role == "assert" and kind in ("next", "response"):
        consequent = str(prop.get("expr") if kind == "next" else prop.get("response") or "")
        edges = sorted({f"{n}({a.strip()})" for n, a, _s, _e in find_calls(consequent)
                        if n in ("rose", "fell")})
        level = not any(n in HISTORY_FUNCS for k in ("trigger", "when")
                        for n, _a, _s, _e in find_calls(str(prop.get(k) or "")))
        if edges and level:
            r.warn("EDGE_AFTER_LEVEL_TRIGGER", where,
                   ", ".join(edges) + " after a level trigger: a trigger that holds for two "
                   "cycles starts a second attempt that needs a second edge, so the check fails "
                   "while the signal simply stays at its new value. Trigger on the event "
                   "(`rose(...)` of the trigger, or `!prev(...)`), or check the level in the "
                   "consequent")
    disabled = kind != "reset_value" and role in ("assert", "cover") \
        and prop.get("disable_reset") is not False
    active = _reset_active(prop, design) if disabled else None
    parts = [when] + [str(prop.get(k) or "") for k in
                      (("expr",) if role == "cover" else ("trigger",))]
    if active and any(x.strip() for x in parts):
        try:
            c = condition(*parts, ports=ports)
            # (an unsatisfiable condition implies everything; that is not this mistake)
            needs_reset = c.implies(condition(active, ports=ports)) \
                and not c.implies(condition(f"!({active})", ports=ports))
        except Exception:  # a comparison failure must not hide the other results
            needs_reset = False
        if needs_reset:
            r.error("PROP_RESET_DISABLED", where,
                    f"the condition requires reset active ({active}), but the property is "
                    "disabled while reset is active, so it is never evaluated (VACUOUS_PASS or "
                    "an unreachable cover). Values during reset: kind `reset_value`; the cycle "
                    "reset is released: `disable_reset: false`")


def validate_contract(manifest: dict[str, Any], contract: dict[str, Any],
                      bundle: dict[str, Any], interface: dict[str, Any],
                      strict: bool = False) -> Validation:
    r = Validation()
    root = project_root(manifest)

    # -- top-level structure -------------------------------------------------------------------
    for key in ("schema_version", "design", "requirements", "properties", "scope"):
        if key not in contract:
            r.error("SCHEMA", "contract", f"missing required key {key!r}")
    if contract.get("schema_version") != "1.0":
        r.error("SCHEMA", "contract", "schema_version must be \"1.0\"")
    for key in ("design", "requirements", "properties", "scope"):
        if key not in contract:
            continue
        if key in ("design", "scope") and not isinstance(contract[key], dict):
            r.error("SCHEMA", "contract", f"{key!r} must be an object")
        if key in ("requirements", "properties") and not isinstance(contract[key], list):
            r.error("SCHEMA", "contract", f"{key!r} must be a list")
    if r.errors:
        return r

    _check_keys(contract, {"schema_version", "design", "requirements", "properties",
                           "scope", "metadata", "provenance", "auxiliary", "models"},
                "contract", r, "contract")

    # Spec models become visible to every expression check as signals of
    # their width (pseudo-ports with direction "model").
    model_ports = _validate_models(contract, interface, r)
    if model_ports:
        interface = {**interface,
                     "ports": list(interface.get("ports") or []) + model_ports}
        env_pure = model_env_pure(contract.get("models") or [], interface)
    else:
        env_pure = set()
    for m in contract.get("models") or []:
        if isinstance(m, dict) and isinstance(m.get("evidence"), dict):
            _check_evidence(m["evidence"], f"model {m.get('name')}", root, bundle, r)

    design = contract.get("design") or {}
    for key in ("name", "top", "clock", "reset", "parameters"):
        if key not in design:
            r.error("SCHEMA", "design", f"missing {key!r}")
    _check_keys(design, DESIGN_KEYS, "design", r, "design")
    _check_keys(design.get("clock") or {}, CLOCK_KEYS, "design.clock", r, "clock")
    _check_keys(design.get("reset") or {}, RESET_KEYS, "design.reset", r, "reset")
    ports = {p["name"]: p for p in interface.get("ports") or []}

    def _validate_clock_obj(obj: dict[str, Any], where: str) -> str:
        sig = str(obj.get("signal") or "")
        edge = str(obj.get("edge") or "posedge")
        if edge not in ("posedge", "negedge"):
            r.error("DESIGN_CLOCK", f"{where}.edge", f"unsupported clock edge {edge!r}")
        if sig and sig not in ports:
            r.error("DESIGN_CLOCK", f"{where}.signal", f"clock {sig!r} is not a top-level port")
        elif sig:
            p = ports[sig]
            if p.get("direction") != "input":
                r.error("DESIGN_CLOCK", f"{where}.signal", f"clock {sig!r} must be an input port")
            if int(p.get("width") or 1) != 1:
                r.error("DESIGN_CLOCK", f"{where}.signal", f"clock {sig!r} must be 1-bit")
        return sig

    def _validate_reset_obj(obj: dict[str, Any], where: str) -> str:
        sig = str(obj.get("signal") or "")
        active = str(obj.get("active") or "low")
        kind = str(obj.get("kind") or "unknown")
        if active not in ("high", "low"):
            r.error("DESIGN_RESET", f"{where}.active", f"unsupported reset polarity {active!r}")
        if kind == "unknown":
            r.error("DESIGN_RESET_KIND", f"{where}.kind",
                    "reset kind must be 'async' or 'sync'; 'unknown' cannot be used to justify a reset model or a proof")
        cycles = int(obj.get("cycles") or 0)
        if cycles and cycles < 2:
            r.error("DESIGN_RESET_CYCLES", f"{where}.cycles",
                    "reset must be active for at least two cycles before monitors arm")
        if sig and sig not in ports:
            r.error("DESIGN_RESET", f"{where}.signal", f"reset {sig!r} is not a top-level port")
        elif sig:
            p = ports[sig]
            if p.get("direction") != "input":
                r.error("DESIGN_RESET", f"{where}.signal", f"reset {sig!r} must be an input port")
            if int(p.get("width") or 1) != 1:
                r.error("DESIGN_RESET", f"{where}.signal", f"reset {sig!r} must be 1-bit")
        return sig

    # default clock/reset
    _validate_clock_obj(design.get("clock") or {}, "design.clock")
    _validate_reset_obj(design.get("reset") or {}, "design.reset")

    declared_clocks: dict[str, dict[str, Any]] = {}
    for i, c in enumerate(design.get("clocks") or []):
        if not isinstance(c, dict):
            r.error("SCHEMA", f"design.clocks[{i}]", "clock entry must be an object")
            continue
        _check_keys(c, CLOCK_KEYS, f"design.clocks[{i}]", r, "clock")
        sig = _validate_clock_obj(c, f"design.clocks[{i}]")
        name = str(c.get("name") or sig or f"clk{i}")
        declared_clocks[name] = c
        if sig:
            declared_clocks.setdefault(sig, c)
    declared_resets: dict[str, dict[str, Any]] = {}
    for i, rs in enumerate(design.get("resets") or []):
        if not isinstance(rs, dict):
            r.error("SCHEMA", f"design.resets[{i}]", "reset entry must be an object")
            continue
        _check_keys(rs, RESET_KEYS, f"design.resets[{i}]", r, "reset")
        sig = _validate_reset_obj(rs, f"design.resets[{i}]")
        name = str(rs.get("name") or sig or f"rst{i}")
        declared_resets[name] = rs
        if sig:
            declared_resets.setdefault(sig, rs)
    # include defaults as resolvable names
    dclk = design.get("clock") or {}
    drst = design.get("reset") or {}
    if dclk.get("signal"):
        declared_clocks.setdefault(str(dclk["signal"]), dclk)
        declared_clocks.setdefault("default", dclk)
    if drst.get("signal"):
        declared_resets.setdefault(str(drst["signal"]), drst)
        declared_resets.setdefault("default", drst)

    # -- design / configuration ----------------------------------------------------------------
    bdesign = bundle.get("design") or {}
    if str(design.get("top")) != str(bdesign.get("top")):
        r.error("DESIGN_TOP", "design.top",
                f"contract top {design.get('top')!r} != design top {bdesign.get('top')!r}")
    if str(design.get("name")) != str(bdesign.get("name")):
        r.warn("DESIGN_NAME", "design.name",
               f"contract name {design.get('name')!r} != bundle name {bdesign.get('name')!r}")
    man_clock = (manifest.get("clock") or {})
    if man_clock.get("signal") and (design.get("clock") or {}).get("signal") != man_clock.get("signal"):
        r.error("DESIGN_CLOCK", "design.clock.signal",
                f"contract clock {(design.get('clock') or {}).get('signal')!r} != "
                f"manifest clock {man_clock.get('signal')!r}")
    man_reset = (manifest.get("reset") or {})
    if man_reset.get("signal") and (design.get("reset") or {}).get("signal") != man_reset.get("signal"):
        r.error("DESIGN_RESET", "design.reset.signal",
                f"contract reset {(design.get('reset') or {}).get('signal')!r} != "
                f"manifest reset {man_reset.get('signal')!r}")
    if man_reset.get("active") and (design.get("reset") or {}).get("active") != man_reset.get("active"):
        r.error("DESIGN_RESET", "design.reset.active",
                f"contract reset polarity {(design.get('reset') or {}).get('active')!r} != "
                f"manifest {man_reset.get('active')!r}")

    expected_params = dict(interface.get("parameters") or {})
    got_params = design.get("parameters") or {}
    for name, value in expected_params.items():
        if name not in got_params:
            r.error("PARAM_MISSING", "design.parameters", f"missing parameter {name}")
        elif got_params[name] != value:
            r.error("PARAM_VALUE", f"design.parameters.{name}",
                    f"contract value {got_params[name]!r} != resolved {value!r}")
    for name in got_params:
        if name not in expected_params:
            r.error("PARAM_EXTRA", f"design.parameters.{name}",
                    f"parameter {name} is not a top-level RTL parameter")
    scope = contract.get("scope") or {}
    _check_keys(scope, SCOPE_KEYS, "scope", r, "scope")
    plan = scope.get("reset_plan")
    plan_modes: list[Any] = []
    if isinstance(plan, str):
        plan_modes = [plan]
    elif isinstance(plan, dict):
        plan_modes = [plan.get("mode")] if plan.get("mode") is not None else []
    elif isinstance(plan, list):
        plan_modes = [x.get("mode") for x in plan if isinstance(x, dict) and x.get("mode") is not None]
        plan_modes += [x for x in plan if isinstance(x, str)]
    elif plan is not None:
        r.error("SCOPE_RESET_PLAN", "scope.reset_plan",
                "reset_plan must be 'free', 'initial_only', {'mode': ...} or a list of plan items")
    for mode in plan_modes:
        if str(mode).strip().lower() not in ("free", "initial_only"):
            r.error("SCOPE_RESET_PLAN", "scope.reset_plan",
                    f"reset_plan mode {mode!r} must be 'free' (default: reset is an unconstrained "
                    "input after the initial reset) or 'initial_only' (reset applied once)")
    if len({str(m).strip().lower() for m in plan_modes}) > 1:
        r.error("SCOPE_RESET_PLAN", "scope.reset_plan", "conflicting reset_plan modes")
    conf = scope.get("configuration") or {}
    for name, value in expected_params.items():
        if name not in conf:
            r.error("SCOPE_MISSING", "scope.configuration", f"missing parameter {name}")
        elif conf[name] != value:
            r.error("SCOPE_VALUE", f"scope.configuration.{name}",
                    f"scope says {conf[name]!r}, resolved value is {value!r}")
    configurations = scope.get("configurations")
    config_ids: set[str] = set()
    if configurations is not None:
        if not isinstance(configurations, list) or not configurations:
            r.error("SCOPE_CONFIGS", "scope.configurations",
                    "configurations must be a non-empty list when present")
            configurations = []
        for i, cfg in enumerate(configurations):
            where_cfg = f"scope.configurations[{i}]"
            if not isinstance(cfg, dict):
                r.error("SCOPE_CONFIGS", where_cfg, "must be an object")
                continue
            cid = str(cfg.get("id") or "")
            if not cid:
                r.error("SCOPE_CONFIGS", where_cfg, "missing id")
            elif cid in config_ids:
                r.error("SCOPE_CONFIGS", where_cfg, f"duplicate configuration id {cid!r}")
            config_ids.add(cid)
            cparams = cfg.get("parameters")
            if not isinstance(cparams, dict):
                r.error("SCOPE_CONFIGS", where_cfg, "parameters must be an object")
                continue
            for name in expected_params:
                if name not in cparams:
                    r.error("SCOPE_CONFIGS", where_cfg,
                            f"configuration {cid!r} is missing parameter {name}")
            for name in cparams:
                if name not in expected_params:
                    r.error("SCOPE_CONFIGS", where_cfg,
                            f"configuration {cid!r} has unknown parameter {name}")
            if cfg.get("status") not in (None, "reviewed", "proposed"):
                r.error("SCOPE_CONFIGS", where_cfg,
                        "status must be 'reviewed' or 'proposed'")
        active = {str(k): v for k, v in conf.items()}
        if configurations and not any(
                all(c.get("parameters", {}).get(k) == v for k, v in active.items())
                for c in configurations if isinstance(c, dict)):
            r.error("SCOPE_CONFIGS", "scope.configurations",
                    "the active scope.configuration is not one of the listed "
                    "configurations")

    # -- requirements --------------------------------------------------------------------------
    bundle_reqs = {str(q["id"]): q for q in bundle.get("requirements") or []}
    spec_sva_reqs = {rid: q for rid, q in bundle_reqs.items() if q.get("spec_sva")}
    spec_sva_waivers = _spec_sva_waivers(root)
    # Every spec-authored SVA item must have a compulsory requirement.
    for si, item in enumerate(bundle.get("spec_sva") or [], 1):
        raw = str(item.get("text") or "").strip()
        if not raw:
            continue
        if not any(str((q.get("spec_sva") or {}).get("text") or "").strip() == raw
                   for q in spec_sva_reqs.values()):
            r.error("SPEC_SVA_REQUIREMENT_MISSING", f"spec_sva[{si}]",
                    "spec contains SVA/assertion text that is not represented by a "
                    "REQ-SVA-### requirement; re-run extraction and approve the updated requirements")
    reqs = contract.get("requirements") or []
    seen_reqs: set[str] = set()
    for i, req in enumerate(reqs):
        if not isinstance(req, dict):
            r.error("SCHEMA", f"requirements[{i}]", "must be an object")
            continue
        rid = str(req.get("id") or "")
        where = f"requirement {rid or i}"
        if not rid:
            r.error("REQ_ID", where, "missing id")
            continue
        if rid in seen_reqs:
            r.error("REQ_DUP", where, f"duplicate requirement {rid}")
        seen_reqs.add(rid)
        if rid not in bundle_reqs:
            r.error("REQ_UNKNOWN", where,
                    f"{rid} is not in the requirement extraction "
                    "(formal/spec/requirements.json)")
            continue
        _check_keys(req, REQUIREMENT_KEYS, where, r, "requirement")
        disp = req.get("disposition")
        if disp not in DISPOSITIONS:
            r.error("REQ_DISPOSITION", where, f"invalid disposition {disp!r}")
        spec_sva = bundle_reqs[rid].get("spec_sva")
        if spec_sva:
            if disp in ("not_formalizable", "out_of_scope", "partially_formalized"):
                if rid not in spec_sva_waivers:
                    r.error("SPEC_SVA_NOT_FORMALIZED", where,
                            "spec-authored SVA is compulsory and cannot be marked "
                            f"{disp!r} without a human-approved entry in "
                            "formal/spec/spec_sva_waivers.json")
                else:
                    r.warn("SPEC_SVA_WAIVED", where,
                           "spec-authored SVA is waived by human approval; this is an "
                           "explicit exception, not a pass")
            want_role = str((spec_sva or {}).get("role") or "assert").lower()
            allowed = {"assert", "assume", "cover"}
            if want_role not in allowed:
                r.error("SPEC_SVA_ROLE", where, f"unknown spec SVA role {want_role!r}")
        owner = str(req.get("owner") or "")
        if owner and owner not in REQUIREMENT_OWNERS:
            r.error("REQ_OWNER", where,
                    f"owner must be one of {sorted(REQUIREMENT_OWNERS)}, got {owner!r}")
        elif not owner:
            owner = ("environment" if disp == "assumption" else
                     "none" if disp in ("not_formalizable", "out_of_scope") else "dut")
        obligations = req.get("obligations")
        if obligations is not None:
            if not isinstance(obligations, list) or not obligations:
                r.error("REQ_OBLIGATIONS", where,
                        "obligations, when present, must be a non-empty list")
            else:
                for ob in obligations:
                    if ob not in OBLIGATIONS:
                        r.error("REQ_OBLIGATIONS", where,
                                f"unknown obligation {ob!r}")
        clarity = str(bundle_reqs[rid].get("clarity") or "clear")
        if disp == "formalized" and clarity != "clear":
            r.error("REQ_UNCLEAR_FORMALIZED", where,
                    f"requirement clarity is {clarity!r}; a non-clear requirement cannot be "
                    "formalized. Its clarification question must be resolved by the spec/RTL owner first (formal-sva does not answer it), or use "
                    "partially_formalized / assumption / not_formalizable / out_of_scope.")
        if clarity != "clear" and not str(req.get("reason") or "").strip():
            r.error("REQ_UNCLEAR_REASON", where,
                    f"clarity is {clarity!r}; the disposition reason must explain how the "
                    "unclear part was handled")
        reason = str(req.get("reason") or "")
        if len(reason.strip()) < 20:
            r.error("REQ_REASON", where, "reason must be a real sentence (>= 20 characters)")
        limitations = req.get("limitations")
        if disp == "partially_formalized":
            if not isinstance(limitations, str) or len(limitations.strip()) < 20:
                r.error("REQ_LIMITATIONS", where,
                        "partially_formalized requires a limitations sentence (>= 20 characters) "
                        "stating which part is not checked")
        elif limitations is not None and (not isinstance(limitations, str)
                                          or len(limitations.strip()) < 20):
            r.error("REQ_LIMITATIONS", where,
                    "limitations, when present, must be a real sentence (>= 20 characters)")
        ev = req.get("evidence")
        if not isinstance(ev, dict):
            r.error("REQ_EVIDENCE", where, "missing evidence object")
        else:
            _check_evidence(ev, where, root, bundle, r, extra_text=str(bundle_reqs[rid].get("text") or ""))
        got_feature = str(req.get("feature") or "")
        want_feature = str(bundle_reqs[rid].get("feature") or "")
        if got_feature and want_feature and got_feature != want_feature:
            r.error("REQ_FEATURE", where,
                    f"feature {got_feature!r} != structured_spec feature {want_feature!r}")
    for rid in bundle_reqs:
        if rid not in seen_reqs:
            r.error("REQ_MISSING", "requirements", f"requirement {rid} has no disposition")

    # -- properties ----------------------------------------------------------------------------
    props = contract.get("properties") or []
    seen_props: set[str] = set()
    by_req: dict[str, list[dict[str, Any]]] = {}
    reset_cycles = int((design.get("reset") or {}).get("cycles") or
                       (manifest.get("_formal") or {}).get("reset_cycles") or 2)
    default_depth = int((manifest.get("_formal") or {}).get("depth") or 12)
    for i, prop in enumerate(props):
        if not isinstance(prop, dict):
            r.error("SCHEMA", f"properties[{i}]", "must be an object")
            continue
        pid = str(prop.get("id") or "")
        where = f"property {pid or i}"
        if not pid:
            r.error("PROP_ID", where, "missing id")
            continue
        if pid in seen_props:
            r.error("PROP_DUP", where, f"duplicate property {pid}")
        seen_props.add(pid)
        rid = str(prop.get("req") or "")
        if rid not in bundle_reqs:
            r.error("PROP_REQ", where, f"req {rid!r} is not a requirement")
        else:
            by_req.setdefault(rid, []).append(prop)
            want_feature = str(bundle_reqs[rid].get("feature") or "")
            got_feature = str(prop.get("feature") or "")
            if got_feature and want_feature and got_feature != want_feature:
                r.error("PROP_FEATURE", where,
                        f"feature {got_feature!r} != requirement feature {want_feature!r}")
        kind = prop.get("kind")
        role = prop.get("role")
        if kind not in KINDS:
            r.error("PROP_KIND", where, f"invalid kind {kind!r}")
        if role not in ROLES:
            r.error("PROP_ROLE", where, f"invalid role {role!r}")
        _check_keys(prop, PROPERTY_KEYS, where, r, "property")
        # multi-clock/reset domain support
        pclk = prop.get("clock")
        if pclk:
            if str(pclk) not in declared_clocks:
                r.error("PROP_CLOCK", where, f"clock {pclk!r} is not declared in design.clock/clocks")
        prst = prop.get("reset")
        if prst:
            if str(prst) not in declared_resets:
                r.error("PROP_RESET", where, f"reset {prst!r} is not declared in design.reset/resets")
        obligation = property_obligation(prop)
        if obligation not in OBLIGATIONS:
            r.error("PROP_OBLIGATION", where,
                    f"cannot infer a verification obligation for kind {kind!r} / role {role!r}")
        elif prop.get("obligation") and prop.get("obligation") != obligation:
            r.error("PROP_OBLIGATION", where,
                    f"obligation {prop.get('obligation')!r} does not match the property "
                    f"shape ({obligation})")
        if obligation == "liveness":
            r.error("PROP_LIVENESS", where,
                    "unbounded liveness is not supported by the portable subset or the "
                    "configured backends; use a bounded response with a spec-justified "
                    "bound, or mark the requirement partially_formalized with the "
                    "missing liveness argument")
        owner = str(prop.get("owner") or "")
        inferred_owner = property_owner(prop)
        if owner and owner not in PROPERTY_OWNERS:
            r.error("PROP_OWNER", where,
                    f"owner must be one of {sorted(PROPERTY_OWNERS)}, got {owner!r}")
        elif owner and owner != inferred_owner:
            r.error("PROP_OWNER", where,
                    f"owner {owner!r} does not match role {role!r} ({inferred_owner})")
        if kind == "cover" and role == "cover" and prop.get("severity") == "error":
            r.warn("COVER_SEVERITY", where,
                   "an error-severity cover is treated as a required reachability "
                   "obligation; confirm the spec requires the scenario to exist")
        if len(str(prop.get("title") or "").strip()) < 8:
            r.error("PROP_TITLE", where, "title must say what is checked (>= 8 characters)")
        ev = prop.get("evidence")
        if not isinstance(ev, dict):
            r.error("PROP_EVIDENCE", where, "missing evidence object")
        else:
            extra = str(bundle_reqs.get(rid, {}).get("text") or "")
            _check_evidence(ev, where, root, bundle, r, extra_text=extra)
        if role == "cover" and kind != "cover":
            r.error("PROP_ROLE_KIND", where, "role cover requires kind cover")
        if kind == "cover" and role != "cover":
            r.error("PROP_ROLE_KIND", where, "kind cover requires role cover")
        if role == "assume" and kind != "always":
            r.error("PROP_ROLE_KIND", where, "role assume is only supported for kind always")
        if role == "assert" and kind == "cover":
            r.error("PROP_ROLE_KIND", where, "kind cover cannot be an assertion")
        if kind in ("response", "stability") and role != "assert":
            r.error("PROP_ROLE_KIND", where, f"kind {kind} must be an assertion")
        if kind == "reset_value" and role != "assert":
            r.error("PROP_ROLE_KIND", where, "kind reset_value must be an assertion")

        if kind in ("always", "reset_value", "cover"):
            if not str(prop.get("expr") or "").strip():
                r.error("PROP_FIELD", where, f"kind {kind} needs `expr`")
            else:
                validate_expr(str(prop.get("expr")), interface, r, f"{where}.expr",
                              allow_history=(kind != "reset_value"))
                if role == "assert" and _is_tautology_expr(str(prop.get("expr") or "")):
                    r.warn("EXPR_TAUTOLOGY", where,
                           "assertion expression is tautological/trivial; it cannot constrain DUT behavior")
        elif kind in ("next", "response", "stability"):
            if not str(prop.get("trigger") or "").strip():
                r.error("PROP_FIELD", where, f"kind {kind} needs `trigger`")
            else:
                validate_expr(str(prop.get("trigger")), interface, r, f"{where}.trigger")
        if kind in ("next",):
            if not str(prop.get("expr") or "").strip():
                r.error("PROP_FIELD", where, "kind next needs `expr`")
            else:
                validate_expr(str(prop.get("expr")), interface, r, f"{where}.expr")
        if kind == "response":
            if not str(prop.get("response") or "").strip():
                r.error("PROP_FIELD", where, "kind response needs `response`")
            else:
                validate_expr(str(prop.get("response")), interface, r, f"{where}.response")
            mn = prop.get("min_delay")
            mx = prop.get("max_delay")
            if not isinstance(mn, int) or not isinstance(mx, int):
                r.error("PROP_DELAY", where, "response needs integer min_delay and max_delay")
            elif not (1 <= mn <= mx <= 64):
                r.error("PROP_DELAY", where, "need 1 <= min_delay <= max_delay <= 64")
            else:
                depth = int(prop.get("depth") or default_depth)
                if depth < reset_cycles + mx + 2:
                    r.error("PROP_DEPTH", where,
                            f"depth {depth} must be >= reset_cycles ({reset_cycles}) + "
                            f"max_delay ({mx}) + 2")
        if kind == "stability":
            if not str(prop.get("signal") or "").strip():
                r.error("PROP_FIELD", where, "kind stability needs `signal`")
            else:
                info = arg_type(str(prop.get("signal")), interface, r, f"{where}.signal")
                if info is None:
                    pass
            cyc = prop.get("cycles")
            if not isinstance(cyc, int) or cyc < 1:
                r.error("PROP_CYCLES", where, "stability needs `cycles` >= 1")
            elif cyc > 64:
                r.error("PROP_CYCLES", where, "stability cycles > 64 is not supported")
        if kind == "reset_value" and prop.get("disable_reset") is True:
            r.error("PROP_RESET", where, "reset_value must not disable reset")
        if prop.get("depth") is not None:
            if not isinstance(prop["depth"], int) or prop["depth"] < 1:
                r.error("PROP_DEPTH", where, "depth must be a positive integer")
            elif prop["depth"] < reset_cycles + 2:
                r.error("PROP_DEPTH", where,
                        f"depth {prop['depth']} must be >= reset_cycles + 2 ({reset_cycles + 2})")
        if prop.get("disable_reset") is not None and not isinstance(prop["disable_reset"], bool):
            r.error("PROP_FIELD", where, "disable_reset must be a boolean")
        if kind != "reset_value" and prop.get("role") != "assume" and prop.get("disable_reset") is not False:
            # (assumptions sample their history during reset too)
            _check_reset_history(prop, design, r, where)
        if prop.get("when"):
            validate_expr(str(prop["when"]), interface, r, f"{where}.when",
                          allow_history=(kind != "reset_value"))
        if prop.get("severity") not in (None, "error", "warning", "info"):
            r.error("PROP_SEVERITY", where, "severity must be error, warning or info")
        used_models = sorted({i for k in ("when", "trigger", "expr", "response", "signal")
                              for i in expr_identifiers(str(prop.get(k) or ""))
                              if (ports.get(i) or {}).get("direction") == "model"})
        if used_models:
            r.info("EXPR_MODEL", where,
                   "relies on spec model(s) " + ", ".join(used_models)
                   + "; the result is only as good as the model's next-state definition")
        if role == "assume":
            for ident in expr_identifiers(str(prop.get("expr") or "")):
                port = ports.get(ident)
                if port and port.get("direction") == "model":
                    if ident not in env_pure:
                        r.error("ASSUME_OUTPUT", where,
                                f"assumption expression references spec model {ident!r}, "
                                "which depends on DUT outputs; an environment assumption "
                                "may only use models built from inputs and parameters")
                    continue
                if port and port.get("direction") != "input":
                    r.error("ASSUME_OUTPUT", where,
                            f"assumption expression references DUT {port.get('direction')} "
                            f"signal {ident!r}; an environment assumption must constrain "
                            "inputs, not assume a DUT guarantee. A DUT handshake signal may "
                            "appear in `when` as a guard, but not in `expr`.")
            # Only ports: functions (prev, rose, ...), parameters and models are not DUT signals.
            guard_outputs = [x for x in expr_identifiers(str(prop.get("when") or ""))
                             if x in ports and (ports.get(x) or {}).get("direction") != "input"]
            if guard_outputs:
                checked = {i for q in props if isinstance(q, dict) and q.get("role") == "assert"
                           for k in ("expr", "response", "signal")
                           for i in expr_identifiers(str(q.get(k) or ""))}
                unchecked = sorted(set(guard_outputs) - checked)
                r.warn("ASSUME_OUTPUT_GUARD", where,
                       "assumption guard references DUT signal(s) "
                       + ", ".join(sorted(set(guard_outputs)))
                       + "; this is allowed only when the signal is a handshake "
                       "qualifier, not when it restates the DUT obligation"
                       + ("" if not unchecked else
                          ". No assertion checks " + ", ".join(unchecked) + ": the environment "
                          "rule then rests on design behaviour nothing verifies; assert what the "
                          "assumption relies on (assume-guarantee)"))
            for other in props:
                if other is prop or other.get("role") != "assert":
                    continue
                if (_norm_expr(other.get("expr")) == _norm_expr(prop.get("expr"))
                        and _norm_expr(other.get("trigger")) == _norm_expr(prop.get("trigger"))
                        and _norm_expr(other.get("when")) == _norm_expr(prop.get("when"))):
                    r.error("ASSUME_ASSERT_SAME", where,
                            f"assumption {pid} is identical to assertion {other.get('id')}; "
                            "this converts a DUT guarantee into an environment rule")
        _check_shape(prop, design, ports, env_pure, r, where)
        if kind == "response":
            delay_source = str(prop.get("delay_source") or "")
            if not delay_source:
                r.warn("PROP_DELAY_SOURCE", where,
                       "response has no delay_source; record whether the bound comes "
                       "from the spec, the interface, the project or an engineering "
                       "decision so the bound is not mistaken for a spec fact")
            elif delay_source not in DELAY_SOURCES:
                r.error("PROP_DELAY_SOURCE", where,
                        f"delay_source must be one of {sorted(DELAY_SOURCES)}")
            elif delay_source == "engineering_decision":
                justification = (str(prop.get("notes") or "") + " "
                                 + str(prop.get("limitations") or "")).strip()
                if len(justification) < 20:
                    r.error("PROP_DELAY_JUSTIFICATION", where,
                            "an engineering-decision bound needs a notes/limitations "
                            "sentence explaining why it is the smallest justified bound")
        intent = prop.get("intent")
        if intent is not None:
            if not isinstance(intent, dict):
                r.error("PROP_INTENT", where, "intent must be an object")
            else:
                _check_keys(intent, INTENT_KEYS, f"{where}.intent", r, "intent")
                if intent.get("type") and intent.get("type") != obligation:
                    r.error("PROP_INTENT", where,
                            f"intent.type {intent.get('type')!r} != inferred obligation "
                            f"{obligation!r}")
                if intent.get("owner") and intent.get("owner") != inferred_owner:
                    r.error("PROP_INTENT", where,
                            f"intent.owner {intent.get('owner')!r} != property owner "
                            f"{inferred_owner!r}")
                sampling = intent.get("sampling")
                if isinstance(sampling, dict):
                    edge = sampling.get("edge")
                    clock_sig = (design.get("clock") or {}).get("signal")
                    if edge and edge != (design.get("clock") or {}).get("edge"):
                        r.error("PROP_INTENT", where,
                                f"intent.sampling.edge {edge!r} != design clock edge "
                                f"{(design.get('clock') or {}).get('edge')!r}")
                    if sampling.get("signal") and sampling.get("signal") != clock_sig:
                        r.error("PROP_INTENT", where,
                                f"intent.sampling.signal {sampling.get('signal')!r} != "
                                f"design clock {clock_sig!r}")
                elif sampling is not None:
                    r.error("PROP_INTENT", where, "intent.sampling must be an object")
                reset_policy = intent.get("reset_policy")
                if reset_policy not in (None, "disabled", "active", "none"):
                    r.error("PROP_INTENT", where,
                            "intent.reset_policy must be disabled, active or none")
                elif reset_policy == "disabled" and prop.get("disable_reset") is False:
                    r.error("PROP_INTENT", where,
                            "intent.reset_policy is disabled but disable_reset is false")
                elif reset_policy == "active" and prop.get("disable_reset") is not False:
                    r.error("PROP_INTENT", where,
                            "intent.reset_policy is active but disable_reset is not false")
                bound_source = intent.get("bound_source")
                if bound_source is not None and bound_source not in DELAY_SOURCES:
                    r.error("PROP_INTENT", where,
                            f"intent.bound_source must be one of {sorted(DELAY_SOURCES)}")
        proof = prop.get("proof")
        if proof is not None:
            if not isinstance(proof, dict):
                r.error("PROP_PROOF", where, "proof must be an object")
            else:
                _check_keys(proof, PROOF_KEYS, f"{where}.proof", r, "proof")
                method = str(proof.get("method") or "")
                if method and method not in ("bmc", "induction", "helper_invariants",
                                             "decomposition", "abstraction",
                                             "bounded_reset_check", "unsupported"):
                    r.error("PROP_PROOF", where, f"unknown proof method {method!r}")
                helpers = proof.get("helpers")
                if helpers is not None and not isinstance(helpers, list):
                    r.error("PROP_PROOF", where, "proof.helpers must be a list of property ids")
                if method in ("helper_invariants", "decomposition", "abstraction"):
                    soundness = str(proof.get("soundness") or "").strip()
                    if len(soundness) < 20:
                        r.error("PROP_PROOF", where,
                                f"proof method {method!r} needs a soundness obligation "
                                "(>= 20 characters) stating what must be proved separately")
        cfg_refs = prop.get("configurations")
        if cfg_refs is not None:
            if not isinstance(cfg_refs, list) or not cfg_refs:
                r.error("PROP_CONFIG", where, "configurations must be a non-empty list")
            else:
                for cid in cfg_refs:
                    if config_ids and str(cid) not in config_ids:
                        r.error("PROP_CONFIG", where,
                                f"configuration {cid!r} is not in scope.configurations")
                if config_ids and not cfg_refs:
                    r.error("PROP_CONFIG", where,
                            "the contract has a configuration matrix; each property must "
                            "name the configurations it covers")
        elif config_ids:
            r.error("PROP_CONFIG", where,
                    "the contract has a configuration matrix; each property must name "
                    "the configurations it covers")

    # -- compulsory spec-authored SVA mapping -------------------------------------------------
    req_map = {str(q.get("id")): q for q in reqs if isinstance(q, dict) and q.get("id")}
    for rid, q in spec_sva_reqs.items():
        sva = q.get("spec_sva") or {}
        want_role = str(sva.get("role") or "assert").lower()
        plist = by_req.get(rid, [])
        if not plist:
            if rid not in spec_sva_waivers:
                r.error("SPEC_SVA_PROPERTY_MISSING", f"requirement {rid}",
                        "spec-authored SVA must map to at least one property; add a "
                        "property with spec_sva_id set to this requirement id, or record "
                        "a human-approved waiver")
            continue
        req = req_map.get(rid) or {}
        for p in plist:
            pid = str(p.get("id") or "?")
            if str(p.get("role") or "") != want_role:
                r.error("SPEC_SVA_ROLE", f"property {pid}",
                        f"spec SVA role is {want_role!r}; property role is "
                        f"{p.get('role')!r}. Do not change assert/assume/cover.")
            if str(p.get("spec_sva_id") or "") != rid:
                r.error("SPEC_SVA_ID", f"property {pid}",
                        f"compulsory spec SVA property must set spec_sva_id={rid!r}")
        declared_ids = req.get("properties")
        if not isinstance(declared_ids, list) or not {str(p.get("id")) for p in plist} <= {str(x) for x in declared_ids}:
            r.error("SPEC_SVA_PROPERTIES_DECLARED", f"requirement {rid}",
                    "requirement.properties must declare every property that discharges "
                    "the compulsory spec SVA")

    # -- disposition <-> properties ------------------------------------------------------------

    for rid, req in req_map.items():
        disp = req.get("disposition")
        plist = by_req.get(rid, [])
        roles = [p.get("role") for p in plist]
        owner = str(req.get("owner") or (
            "environment" if disp == "assumption" else
            "none" if disp in ("not_formalizable", "out_of_scope") else "dut"))
        breq = bundle_reqs.get(rid) or {}
        hint = str(breq.get("sva_hint") or "")
        category = str(breq.get("category") or "").lower()
        text_l = str(breq.get("text") or "").lower()
        reachability_only = (hint == "cover" or category in ("reachability", "coverage")
                             or "reachable" in text_l or "reachability" in text_l)
        if disp in ("formalized", "partially_formalized"):
            has_assert = any(x == "assert" for x in roles)
            prop_obls = [property_obligation(p) for p in plist]
            if not has_assert and not (disp == "formalized" and reachability_only):
                r.error("REQ_NO_ASSERT", f"requirement {rid}",
                        f"disposition is {disp} but it has no assertion; a cover or "
                        "assumption cannot discharge a safety, bounded-response or "
                        "liveness obligation")
            if disp == "formalized" and not has_assert and not reachability_only:
                r.error("REQ_COVER_ONLY", f"requirement {rid}",
                        "a non-reachability requirement cannot be formalized by a "
                        "cover alone")
            if owner == "environment" and has_assert:
                r.error("REQ_OWNERSHIP", f"requirement {rid}",
                        "owner is environment but the requirement has DUT assertions; "
                        "split environment rules from DUT guarantees")
            declared_obls = req.get("obligations") or []
            if "liveness" in declared_obls and disp == "formalized":
                r.error("REQ_LIVENESS_DISCHARGE", f"requirement {rid}",
                        "declared liveness obligation cannot be fully discharged by the "
                        "supported safety/bounded checkers; mark partially_formalized and "
                        "record the missing liveness argument")
            if "safety" in declared_obls and prop_obls and all(o == "reachability" for o in prop_obls):
                r.error("REQ_OBLIGATION_MISMATCH", f"requirement {rid}",
                        "declared safety obligation cannot be discharged by reachability/cover properties alone")
        elif disp == "assumption":
            if "assume" not in roles:
                r.error("REQ_NO_ASSUME", f"requirement {rid}",
                        "disposition is assumption but it has no assume property")
            if "assert" in roles:
                r.warn("REQ_ASSUME_ASSERT", f"requirement {rid}",
                       "marked assumption but also has assertions; split the requirement or use formalized")
            if owner == "dut":
                r.error("REQ_OWNERSHIP", f"requirement {rid}",
                        "a requirement owned by the DUT cannot be discharged only by "
                        "an environment assumption; this weakens the obligation")
        elif disp in ("not_formalizable", "out_of_scope"):
            if plist:
                r.error("REQ_HAS_PROP", f"requirement {rid}",
                        f"disposition is {disp} but properties cite it: "
                        + ", ".join(str(p.get('id')) for p in plist))
        declared = req.get("properties")
        if declared is not None:
            if not isinstance(declared, list):
                r.error("REQ_PROPERTIES", f"requirement {rid}",
                        "properties must be a list of property ids")
            else:
                actual = {str(p.get("id")) for p in plist}
                for pid in declared:
                    if str(pid) not in actual:
                        r.error("REQ_PROPERTIES", f"requirement {rid}",
                                f"declares property {pid!r} but no property cites {rid}")
                for pid in actual - {str(x) for x in declared}:
                    r.warn("REQ_PROPERTIES_UNDECLARED", f"requirement {rid}",
                           f"property {pid!r} cites {rid} but is not in the "
                           "requirement's properties list")
        if rid in bundle_reqs:
            hint = bundle_reqs[rid].get("sva_hint")
            if hint == "static" and disp == "formalized":
                r.warn("STATIC_FORMALIZED", f"requirement {rid}",
                       "sva_hint is static (structural); a temporal property needs an explicit "
                       "reason in the contract")
            if hint == "property" and disp == "not_formalizable":
                r.warn("PROPERTY_NOT_FORMALIZED", f"requirement {rid}",
                       "sva_hint says property but the requirement is marked not_formalizable")
            if hint == "assume" and disp != "assumption":
                r.warn("ASSUME_NOT_ASSUMPTION", f"requirement {rid}",
                       "sva_hint says assume but the disposition is not assumption")
            if hint == "cover" and not any(p.get("role") == "cover" for p in plist):
                r.warn("COVER_MISSING", f"requirement {rid}",
                       "sva_hint says cover but no cover property cites it")

    # -- feature / requirement coverage --------------------------------------------------------
    features = bundle.get("features") or []
    req_by_id = bundle_reqs
    for feature in features:
        fid = str(feature.get("id") or "")
        if not fid:
            continue
        f_reqs = [rid for rid in (feature.get("requirements") or []) if rid in req_map]
        if not f_reqs:
            r.warn("FEATURE_EMPTY", f"feature {fid}", "feature has no requirement in structured_spec")
            continue
        formalized = [rid for rid in f_reqs
                      if req_map[rid].get("disposition") in ("formalized", "partially_formalized")]
        documented = [rid for rid in f_reqs if req_map[rid].get("disposition") in
                      ("not_formalizable", "out_of_scope")]
        assumptions = [rid for rid in f_reqs if req_map[rid].get("disposition") == "assumption"]
        if not formalized and not documented:
            code = "FEATURE_GAP" if str(feature.get("class", "")).lower().startswith("mand") else "FEATURE_OPTIONAL_GAP"
            (r.error if code == "FEATURE_GAP" else r.warn)(
                code, f"feature {fid}",
                f"{len(f_reqs)} requirement(s), none formalized or documented as not formalizable"
                + (f"; assumptions: {', '.join(assumptions)}" if assumptions else ""))
    # Assumption satisfiability / vacuity hints.
    if any(p.get("role") == "assume" for p in props) and not any(p.get("role") == "cover" for p in props):
        r.warn("NO_COVER", "properties", "there are assumptions but no cover property; "
               "an unsatisfiable assumption makes every proof vacuous")
    if not any(p.get("role") == "cover" for p in props):
        r.warn("NO_COVER", "properties", "no cover property: reachability of triggers is not checked")
    if any(p.get("role") == "assume" for p in props):
        for p in props:
            if p.get("role") == "assume" and not p.get("when") and p.get("kind") == "always":
                r.warn("ASSUME_ALWAYS", f"property {p.get('id')}",
                       "an unguarded assume constrains every cycle; confirm it is an environment rule")

    # -- provenance / auxiliary state ----------------------------------------------------------
    metadata = contract.get("metadata")
    if metadata is not None and not isinstance(metadata, dict):
        r.error("SCHEMA", "metadata", "metadata must be an object")
    provenance = contract.get("provenance")
    if provenance is not None:
        if not isinstance(provenance, dict):
            r.error("PROVENANCE", "provenance", "provenance must be an object")
        else:
            for key in ("model", "prompt_versions", "input_hashes", "validation_feedback",
                        "repair_history", "candidates"):
                if key in provenance and provenance[key] is None:
                    r.error("PROVENANCE", f"provenance.{key}", "must not be null")
            prompt_versions = provenance.get("prompt_versions")
            if prompt_versions is not None and not isinstance(prompt_versions, dict):
                r.error("PROVENANCE", "provenance.prompt_versions", "must be an object")
            repair = provenance.get("repair_history")
            if repair is not None and not isinstance(repair, list):
                r.error("PROVENANCE", "provenance.repair_history", "must be a list")
            if not provenance.get("model"):
                r.warn("PROVENANCE_MODEL", "provenance",
                       "record the generating model/agent so a result can be reproduced")
    else:
        r.warn("PROVENANCE_MISSING", "contract",
               "no provenance block: record the model, prompt/template versions, input "
               "hashes, validation feedback and repair history with the contract")
    auxiliary = contract.get("auxiliary")
    if auxiliary is not None:
        if not isinstance(auxiliary, dict):
            r.error("AUXILIARY", "auxiliary", "auxiliary must be an object")
        else:
            for key in ("scoreboards", "reference_models", "symbolic_transactions",
                        "bindings", "limitations"):
                if key in auxiliary and not isinstance(auxiliary[key], list):
                    r.error("AUXILIARY", f"auxiliary.{key}", "must be a list")
            for item in auxiliary.get("limitations") or []:
                if not isinstance(item, dict) or not item.get("label") or not item.get("reason"):
                    r.error("AUXILIARY", "auxiliary.limitations",
                            "each limitation needs a label and a reason")
                elif item.get("label") not in ("unsupported_by_skill",
                                               "unsupported_by_backend",
                                               "not_implemented",
                                               "reviewed_abstraction"):
                    r.error("AUXILIARY", "auxiliary.limitations",
                            f"unknown limitation label {item.get('label')!r}")

    # -- stats ---------------------------------------------------------------------------------
    dispositions: dict[str, int] = {k: 0 for k in DISPOSITIONS}
    for req in req_map.values():
        if req.get("disposition") in dispositions:
            dispositions[req["disposition"]] += 1
    r.stats = {
        "requirements": len(req_map),
        "features": len(features),
        "properties": len(props),
        "assertions": sum(1 for p in props if p.get("role") == "assert"),
        "assumptions": sum(1 for p in props if p.get("role") == "assume"),
        "covers": sum(1 for p in props if p.get("role") == "cover"),
        "obligations": {
            key: sum(1 for p in props if property_obligation(p) == key)
            for key in sorted(OBLIGATIONS)
        },
        "owners": {
            key: sum(1 for p in props if property_owner(p) == key)
            for key in sorted(PROPERTY_OWNERS)
        },
        "dispositions": dispositions,
        "clarity": {
            "clear": sum(1 for q in bundle_reqs.values()
                         if str(q.get("clarity") or "clear") == "clear"),
            "unclear": sum(1 for q in bundle_reqs.values()
                           if str(q.get("clarity") or "clear") != "clear"),
        },
        "parameters": expected_params,
        "configurations": len(config_ids) or 1,
        "reset_cycles": reset_cycles,
        "depth": default_depth,
        "models": len(model_ports),
    }
    validate_domains(contract, bundle, interface, r)
    if strict:
        # In strict mode warnings about a missing formalization decision become errors.
        for w in list(r.warnings):
            if w.code in ("FEATURE_OPTIONAL_GAP", "PROPERTY_NOT_FORMALIZED",
                          "STATIC_FORMALIZED", "ASSUME_NOT_ASSUMPTION"):
                r.errors.append(w)
                r.warnings.remove(w)
    return r


# -- spec models --------------------------------------------------------------------------------

def _param_env(interface: dict[str, Any]) -> dict[str, int]:
    env: dict[str, int] = {}
    for key in ("parameters", "localparams"):
        for name, value in (interface.get(key) or {}).items():
            if isinstance(value, int):
                env[str(name)] = value
    return env


def resolve_model_width(width: Any, env: dict[str, int]) -> int | None:
    if isinstance(width, bool):
        return None
    if isinstance(width, int):
        return width
    if isinstance(width, str) and width.strip():
        return const_eval(width, env)
    return None


def model_pseudo_ports(models: list[dict[str, Any]], interface: dict[str, Any]) -> list[dict[str, Any]]:
    """Models as signals of their width (direction ``model``) for expression checks."""
    env = _param_env(interface)
    out: list[dict[str, Any]] = []
    for m in models or []:
        if not isinstance(m, dict) or not m.get("name"):
            continue
        w = resolve_model_width(m.get("width"), env)
        if not isinstance(w, int) or w < 1:
            continue
        out.append({"name": str(m["name"]), "direction": "model", "width": w,
                    "dims": [f"[{w - 1}:0]"] if w > 1 else [], "signed": False})
    return out


def model_env_pure(models: list[dict[str, Any]], interface: dict[str, Any]) -> set[str]:
    """Models whose next state depends (transitively) only on inputs/parameters."""
    ports = {p["name"]: p for p in interface.get("ports") or []}
    by_name = {str(m.get("name")): m for m in models or [] if isinstance(m, dict)}
    pure = set(by_name)
    changed = True
    while changed:
        changed = False
        for name in sorted(pure):
            m = by_name[name]
            for ident in expr_identifiers(str(m.get("next") or "")):
                port = ports.get(ident)
                if ident in by_name:
                    if ident not in pure:
                        pure.discard(name)
                        changed = True
                        break
                elif port is not None and port.get("direction") not in ("input",):
                    pure.discard(name)
                    changed = True
                    break
    return pure


def _validate_models(contract: dict[str, Any], interface: dict[str, Any],
                     r: Validation) -> list[dict[str, Any]]:
    models = contract.get("models")
    if models is None:
        return []
    if not isinstance(models, list):
        r.error("MODEL_SCHEMA", "models", "models must be a list")
        return []
    ports = {p["name"] for p in interface.get("ports") or []}
    params = set(interface.get("parameters") or {}) | set(interface.get("localparams") or {})
    env = _param_env(interface)
    seen: set[str] = set()
    for i, m in enumerate(models):
        where = f"models[{i}]"
        if not isinstance(m, dict):
            r.error("MODEL_SCHEMA", where, "model must be an object")
            continue
        _check_keys(m, MODEL_KEYS, where, r, "model")
        name = str(m.get("name") or "")
        where = f"model {name or i}"
        if not MODEL_NAME_RE.match(name):
            r.error("MODEL_NAME", where,
                    "model name must match m_<lowercase letters, digits, underscores>")
        if name in seen:
            r.error("MODEL_NAME", where, f"duplicate model {name!r}")
        if name in ports or name in params:
            r.error("MODEL_NAME", where, f"model {name!r} clashes with a port or parameter")
        seen.add(name)
        w = resolve_model_width(m.get("width"), env)
        if not isinstance(w, int) or w < 1 or w > MODEL_MAX_WIDTH:
            r.error("MODEL_WIDTH", where,
                    f"width {m.get('width')!r} must be an integer or parameter expression "
                    f"resolving to 1..{MODEL_MAX_WIDTH}")
        if not str(m.get("next") or "").strip():
            r.error("MODEL_NEXT", where, "model needs a `next` expression")
        rv = m.get("reset_value", 0)
        if const_eval(str(rv), env) is None:
            r.error("MODEL_RESET_VALUE", where,
                    f"reset_value {rv!r} must be a constant expression over parameters")
        if len(str(m.get("description") or "").strip()) < 8:
            r.error("MODEL_DESCRIPTION", where, "description must say what the model tracks")
    pseudo = model_pseudo_ports(models, interface)
    if not pseudo:
        return []
    xiface = {**interface, "ports": list(interface.get("ports") or []) + pseudo}
    for m in models:
        if not isinstance(m, dict) or not str(m.get("next") or "").strip():
            continue
        where = f"model {m.get('name')}.next"
        sub = Validation()
        validate_expr(str(m["next"]), xiface, sub, where)
        for e in sub.errors:
            if e.code == "EXPR_INTERNAL_SIGNAL":
                r.error("MODEL_SIGNAL", e.where,
                        e.message.split(";")[0] + "; a model may only read ports, parameters "
                        "and other models")
            else:
                r.errors.append(e)
        r.warnings.extend(sub.warnings)
    return pseudo


# -- clock / reset domains ----------------------------------------------------------------------

def _clock_list(design: dict[str, Any]) -> list[dict[str, Any]]:
    """Declared clocks: design.clocks plus design.clock when it is not listed."""
    out: list[dict[str, Any]] = [c for c in design.get("clocks") or [] if isinstance(c, dict)]
    primary = design.get("clock") or {}
    if primary.get("signal") and not any(str(c.get("signal")) == str(primary["signal"])
                                         for c in out):
        out.insert(0, primary)
    return out


def _reset_list(design: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = [r for r in design.get("resets") or [] if isinstance(r, dict)]
    primary = design.get("reset") or {}
    if primary.get("signal") and not any(str(r.get("signal")) == str(primary["signal"])
                                         for r in out):
        out.insert(0, primary)
    return out


def _clock_aliases(c: dict[str, Any]) -> set[str]:
    return {str(x) for x in (c.get("name"), c.get("signal"), c.get("domain")) if x}


def _find_clock(clocks: list[dict[str, Any]], key: Any) -> dict[str, Any] | None:
    if not key:
        return None
    key = str(key)
    for c in clocks:
        if key in (str(c.get("name") or ""), str(c.get("signal") or "")):
            return c
    for c in clocks:
        if key == str(c.get("domain") or ""):
            return c
    return None


def _find_reset(resets: list[dict[str, Any]], key: Any) -> dict[str, Any] | None:
    if not key:
        return None
    for rs in resets:
        if str(key) in (str(rs.get("name") or ""), str(rs.get("signal") or "")):
            return rs
    return None


def _domain_signals(entries: Any) -> set[str]:
    out: set[str] = set()
    for e in entries or []:
        if isinstance(e, dict) and e.get("signal"):
            out.add(str(e["signal"]))
        elif isinstance(e, str):
            out.add(e)
    return out


def validate_domains(contract: dict[str, Any], bundle: dict[str, Any],
                     interface: dict[str, Any], r: Validation) -> None:
    """Multi-clock/reset domain rules shared by every backend.

    * every reset is bound to a declared clock of the same domain;
    * derived clocks name a declared, non-derived source and divide_by >= 2;
    * with more than one clock, every property names its domain explicitly;
    * cross-domain ``response`` targets an existing, different domain;
    * contract domains equal the domains the design inference recorded;
    * signals sampled outside their structural domain are flagged for review.
    """
    design = contract.get("design") or {}
    clocks = _clock_list(design)
    resets = _reset_list(design)
    bdesign = bundle.get("design") or {}
    bclocks = bdesign.get("clocks")
    multi = len({str(c.get("signal")) for c in clocks if c.get("signal")}) > 1 or (
        isinstance(bclocks, list) and len(_domain_signals(bclocks)) > 1)

    # derived clocks
    for i, c in enumerate(design.get("clocks") or []):
        if not isinstance(c, dict) or ("source" not in c and "divide_by" not in c):
            continue
        where = f"design.clocks[{i}]"
        src = _find_clock(clocks, c.get("source"))
        n = c.get("divide_by")
        if src is None or src is c:
            r.error("DESIGN_DERIVED_CLOCK", where,
                    f"derived clock source {c.get('source')!r} is not a declared clock")
        elif src.get("source") or src.get("divide_by"):
            r.error("DESIGN_DERIVED_CLOCK", where,
                    f"derived clock source {c.get('source')!r} is itself derived")
        if not isinstance(n, int) or isinstance(n, bool) or n < 2:
            r.error("DESIGN_DERIVED_CLOCK", where, "divide_by must be an integer >= 2")
        if str(c.get("edge") or "posedge") != "posedge":
            r.error("DESIGN_DERIVED_CLOCK", where, "a derived clock must be posedge")

    # resets bound to clocks
    for i, rs in enumerate(resets):
        where = ("design.reset" if rs is design.get("reset")
                 else f"design.resets[{(design.get('resets') or []).index(rs)}]")
        clk_key = rs.get("clock")
        if not clk_key:
            if multi and rs is not design.get("reset"):
                r.error("DESIGN_RESET_CLOCK", where,
                        "with more than one clock every reset must name its `clock`")
            continue
        clk = _find_clock(clocks, clk_key)
        if clk is None:
            r.error("DESIGN_RESET_CLOCK", where, f"reset clock {clk_key!r} is not a declared clock")
            continue
        if rs.get("domain") and clk.get("domain") and str(rs["domain"]) != str(clk["domain"]):
            r.error("DESIGN_RESET_CLOCK", where,
                    f"reset domain {rs['domain']!r} != domain {clk['domain']!r} of its clock "
                    f"{clk_key!r}")

    # reset sequencing: release_after names existing resets, no self, no cycle
    def _reset_where(rs: dict[str, Any]) -> str:
        if rs is design.get("reset"):
            return "design.reset"
        return f"design.resets[{(design.get('resets') or []).index(rs)}]"

    deps: dict[str, list[str]] = {}
    for rs in resets:
        raw = rs.get("release_after")
        if raw is None or raw == "" or raw == []:
            continue
        where = _reset_where(rs)
        names = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else None
        if names is None or not all(isinstance(n, str) and n for n in names):
            r.error("DESIGN_RESET_ORDER", where,
                    "release_after must be a reset name or a list of reset names")
            continue
        me = str(rs.get("signal") or "")
        for n in names:
            other = _find_reset(resets, n)
            if other is None:
                r.error("DESIGN_RESET_ORDER", where,
                        f"release_after names unknown reset {n!r}")
            elif other is rs or str(other.get("signal")) == me:
                r.error("DESIGN_RESET_ORDER", where, "a reset cannot be released after itself")
            else:
                deps.setdefault(me, []).append(str(other.get("signal")))
    state: dict[str, int] = {}

    def _cycle_from(node: str, path: list[str]) -> list[str] | None:
        state[node] = 1
        for nxt in deps.get(node, []):
            if state.get(nxt) == 1:
                return path + [node, nxt]
            if state.get(nxt) is None:
                found = _cycle_from(nxt, path + [node])
                if found:
                    return found
        state[node] = 2
        return None

    for node in sorted(deps):
        if state.get(node) is None:
            cyc = _cycle_from(node, [])
            if cyc:
                r.error("DESIGN_RESET_ORDER", "design.resets",
                        "release_after order has a cycle: " + " -> ".join(cyc))
                break

    # contract domains == inferred design domains
    for key, mine in (("clocks", clocks), ("resets", resets)):
        theirs = bdesign.get(key)
        if not isinstance(theirs, list) or not theirs:
            continue
        a, b = _domain_signals(mine), _domain_signals(theirs)
        if a != b:
            r.error("DESIGN_DOMAINS_MISMATCH", f"design.{key}",
                    f"contract {key} {sorted(a)} != design {key} {sorted(b)} "
                    f"(missing in contract: {sorted(b - a)}; extra in contract: {sorted(a - b)})")

    # spec models: explicit domain with several clocks, no cross-domain next
    models = [m for m in contract.get("models") or [] if isinstance(m, dict) and m.get("name")]
    model_home: dict[str, dict[str, Any] | None] = {}
    for m in models:
        where = f"model {m.get('name')}"
        if m.get("domain") and _find_clock(clocks, m.get("domain")) is None:
            r.error("MODEL_DOMAIN", where, f"domain {m.get('domain')!r} is not a declared domain")
        if m.get("clock") and _find_clock(clocks, m.get("clock")) is None:
            r.error("MODEL_DOMAIN", where, f"clock {m.get('clock')!r} is not a declared clock")
        if m.get("reset") and _find_reset(resets, m.get("reset")) is None:
            r.error("MODEL_DOMAIN", where, f"reset {m.get('reset')!r} is not a declared reset")
        if multi and not m.get("domain") and not m.get("clock"):
            r.error("MODEL_DOMAIN_REQUIRED", where,
                    "the design has more than one clock; name the model's `domain` or `clock`")
        model_home[str(m["name"])] = (_find_clock(clocks, m.get("clock"))
                                      or _find_clock(clocks, m.get("domain"))
                                      or (clocks[0] if clocks else None))
    for m in models:
        home = model_home.get(str(m["name"]))
        for ident in sorted(set(expr_identifiers(str(m.get("next") or "")))):
            other = model_home.get(ident, False)
            if other is False or home is None or other is None:
                continue
            if str(other.get("signal")) != str(home.get("signal")):
                r.error("MODEL_DOMAIN", f"model {m['name']}.next",
                        f"model {ident!r} belongs to clock {other.get('signal')!r} but "
                        f"{m['name']!r} is clocked by {home.get('signal')!r}; a model may only "
                        "read models of its own clock domain")

    domains_of_signal = (bundle.get("interface") or {}).get("signal_domains") or {}
    for i, prop in enumerate(contract.get("properties") or []):
        if not isinstance(prop, dict):
            continue
        pid = str(prop.get("id") or i)
        where = f"property {pid}"
        if prop.get("domain") and _find_clock(clocks, prop.get("domain")) is None:
            r.error("PROP_DOMAIN", where, f"domain {prop.get('domain')!r} is not a declared domain")
        if multi and not prop.get("domain") and not prop.get("clock"):
            r.error("PROP_DOMAIN_REQUIRED", where,
                    "the design has more than one clock; name the property's `domain` or "
                    "`clock` explicitly (there is no default domain)")
        src = _find_clock(clocks, prop.get("clock")) or _find_clock(clocks, prop.get("domain")) \
            or (clocks[0] if clocks else None)

        dst = None
        xkeys = [k for k in ("response_domain", "response_clock", "response_reset") if prop.get(k)]
        if xkeys:
            if prop.get("kind") != "response":
                r.error("PROP_RESPONSE_DOMAIN", where,
                        f"{', '.join(xkeys)} is only allowed on kind response")
            dkey = prop.get("response_domain")
            ckey = prop.get("response_clock")
            if not dkey and not ckey:
                r.error("PROP_RESPONSE_DOMAIN", where,
                        "response_reset needs response_domain or response_clock")
            dst = _find_clock(clocks, dkey) if dkey else None
            if dkey and dst is None:
                r.error("PROP_RESPONSE_DOMAIN", where,
                        f"response_domain {dkey!r} is not a declared domain")
            if ckey:
                cdst = _find_clock(clocks, ckey)
                if cdst is None:
                    r.error("PROP_RESPONSE_DOMAIN", where,
                            f"response_clock {ckey!r} is not a declared clock")
                elif dst is not None and cdst is not dst:
                    r.error("PROP_RESPONSE_DOMAIN", where,
                            "response_domain and response_clock name different clocks")
                dst = dst or cdst
            if prop.get("response_reset") and _find_reset(resets, prop["response_reset"]) is None:
                r.error("PROP_RESPONSE_DOMAIN", where,
                        f"response_reset {prop['response_reset']!r} is not a declared reset")
            if dst is not None and src is not None and str(dst.get("signal")) == str(src.get("signal")):
                r.error("PROP_RESPONSE_DOMAIN", where,
                        "response_domain must differ from the property's own domain")

        if src is not None and model_home:
            for key in ("when", "trigger", "expr", "response", "signal"):
                home = dst if (key == "response" and dst is not None) else src
                for ident in sorted(set(expr_identifiers(str(prop.get(key) or "")))):
                    mh = model_home.get(ident)
                    if mh is not None and str(mh.get("signal")) != str(home.get("signal")):
                        r.warn("EXPR_CROSS_DOMAIN", f"{where}.{key}",
                               f"spec model {ident!r} is clocked by {mh.get('signal')!r} but "
                               f"sampled on {home.get('signal')!r}; review the asynchronous "
                               "sampling")
        if not domains_of_signal or src is None:
            continue
        for key in ("when", "trigger", "expr", "response"):
            text = str(prop.get(key) or "")
            if not text.strip():
                continue
            home = dst if (key == "response" and dst is not None) else src
            aliases = _clock_aliases(home)
            for ident in sorted(set(expr_identifiers(text))):
                doms = domains_of_signal.get(ident)
                if not doms:
                    continue
                doms = {str(d) for d in (doms if isinstance(doms, list) else [doms])}
                if not doms & aliases:
                    r.warn("EXPR_CROSS_DOMAIN", f"{where}.{key}",
                           f"signal {ident!r} belongs to domain(s) {sorted(doms)} but is sampled "
                           f"in domain {sorted(aliases)}; asynchronous sampling of another "
                           "domain's signal is only legitimate for synchronizer outputs -- review it")


def _check_evidence(ev: dict[str, Any], where: str, root: Path, bundle: dict[str, Any],
                    result: Validation, extra_text: str = "") -> None:
    """Check evidence against the declared source span, not the whole document.

    ``extra_text`` is retained for call-site compatibility but deliberately not
    searched: a quote that only occurs in the requirement statement (which the
    model wrote) is not evidence from the specification.
    """
    _check_keys(ev, EVIDENCE_KEYS, f"{where}.evidence", result, "evidence")
    section = str(ev.get("section") or "").strip()
    quote = str(ev.get("quote") or "").strip()
    if not section:
        result.error("EVIDENCE_SECTION", where, "evidence.section is empty")
    if len(quote) < 20 or len(words(quote)) < 3:
        result.error("EVIDENCE_QUOTE", where,
                     "evidence.quote must be a verbatim sentence/clause (>= 20 chars, >= 3 words)")
        return
    spec_path = (bundle.get("spec") or {}).get("markdown")
    spec_text = ""
    if spec_path:
        try:
            spec_text = resolve_path(root, spec_path).read_text(encoding="utf-8")
        except OSError:
            result.error("SPEC_MISSING", where, f"cannot read spec Markdown {spec_path}")
            return
    else:
        result.error("SPEC_MISSING", where, "bundle has no spec Markdown path")
        return
    recorded_sha = str(ev.get("source_sha256") or "")
    current_sha = str((bundle.get("sources") or {}).get("spec_markdown", {}).get("sha256")
                      or sha256_file(resolve_path(root, spec_path)))
    if recorded_sha and recorded_sha != current_sha:
        result.error("EVIDENCE_REVISION", where,
                     "evidence.source_sha256 does not match the current spec revision; "
                     "re-read the changed section and re-approve the quote")
    start, end, found = _section_span(spec_text, section)
    if not found:
        result.error("EVIDENCE_SECTION", where,
                     f"evidence.section {section!r} is neither a line range nor a "
                     "heading whose text exactly matches in the specification")
        return
    spec_lines = spec_text.splitlines()
    source_lines = ev.get("source_lines")
    if source_lines not in (None, "", []):
        rng = _line_range(source_lines)
        if rng is None or rng[0] > len(spec_lines):
            result.error("EVIDENCE_SOURCE_LINES", where,
                         f"evidence.source_lines {source_lines!r} is not a valid line range "
                         "of the specification")
            return
        if rng[0] - 1 < start or min(rng[1], len(spec_lines)) > end:
            result.error("EVIDENCE_SOURCE_LINES", where,
                         f"evidence.source_lines {source_lines!r} lies outside the declared "
                         f"section {section!r} (lines {start + 1}-{end})")
            return
        start, end = rng[0] - 1, min(rng[1], len(spec_lines))
    selected = "\n".join(spec_lines[start:end])
    if normalize_text(quote) not in normalize_text(selected):
        result.error("EVIDENCE_OUTSIDE_SOURCE", where,
                     f"evidence quote is not verbatim inside the declared "
                     f"{'source_lines' if source_lines not in (None, '', []) else 'section'} "
                     f"{source_lines or section!r}: {quote[:160]!r}")


def _bundle_is_current(manifest: dict[str, Any], paths: dict[str, Path]) -> bool:
    """True when the bundle was built from the current spec, extraction and RTL."""
    if not paths["bundle"].is_file():
        return False
    try:
        bundle = read_json(paths["bundle"])
    except FvError:
        return False
    sources = bundle.get("sources") or {}
    spec = manifest.get("spec") or {}
    spec_markdown = resolve_path(project_root(manifest),
                                spec.get("markdown") or "spec/spec.md")
    checks = (
        ("spec_markdown", spec_markdown),
        ("requirements", paths["requirements"]),
        ("extraction", paths["extraction"]),
    )
    for source_key, path in checks:
        record = sources.get(source_key) or {}
        if record.get("sha256"):
            if not path.is_file() or sha256_file(path) != record["sha256"]:
                return False
    design = sources.get("design") or {}
    if design.get("sha256") and sha256_file(Path(manifest["_path"])) != design["sha256"]:
        return False
    recorded_rtl = sources.get("rtl_set_sha256") or ""
    if recorded_rtl:
        current = source_files(manifest)
        if current["missing"] or sha256_paths(current["sources"]) != recorded_rtl:
            return False
    return True


def load_contract(manifest: dict[str, Any], contract_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Load (contract, bundle, interface) and rebuild a stale bundle if needed."""
    paths = {k: Path(v) for k, v in manifest["_paths"].items()}
    cpath = contract_path or paths["contract"]
    if not cpath.is_file():
        raise FvError(
            f"contract not found: {cpath}\n"
            "Write it from formal/schemas/input_bundle.json using prompts/contract.md, "
            "then run `fv.py validate`."
        )
    contract = read_json(cpath)
    if not paths["interface"].is_file() or not _bundle_is_current(manifest, paths):
        from fv_bundle import prepare
        prepare(manifest, paths["bundle"], quiet=True)
    bundle = read_json(paths["bundle"])
    interface = read_json(paths["interface"])
    return contract, bundle, interface


def render_contract_markdown(contract: dict[str, Any], bundle: dict[str, Any] | None = None,
                             validation: Validation | None = None) -> str:
    design = contract.get("design") or {}
    reqs = contract.get("requirements") or []
    props = contract.get("properties") or []
    by_req: dict[str, list[dict[str, Any]]] = {}
    for p in props:
        by_req.setdefault(str(p.get("req") or ""), []).append(p)
    lines: list[str] = []
    lines.append(f"# Formal Contract Review: {design.get('top','(unknown)')}")
    lines.append("")
    lines.append("Human-readable review artifact. The source of truth is `formal/schemas/formal_contract.json`.")
    lines.append("Generated SVA checker source (`formal/src/generated/...`) is optional for review; focus on requirements, properties, assumptions, and evidence.")
    lines.append("")
    lines.append("## Design")
    lines.append("")
    lines.append(f"- Top: `{design.get('top','')}`")
    clock = design.get("clock") or {}
    reset = design.get("reset") or {}
    if clock:
        lines.append(f"- Clock: `{clock.get('signal','')}` ({clock.get('edge','')})")
    if reset:
        lines.append(f"- Reset: `{reset.get('signal','')}` ({reset.get('active','')}-active, {reset.get('kind','')})")
    if validation is not None:
        lines.append(f"- Validation: {'OK' if validation.ok else 'FAILED'} ({len(validation.errors)} errors, {len(validation.warnings)} warnings)")
    lines.append("")
    lines.append("## Requirements")
    lines.append("")
    for r in reqs:
        rid = str(r.get("id",""))
        disp = str(r.get("disposition",""))
        lines.append(f"### {rid} [{disp}]")
        text = ""
        if bundle:
            for br in (bundle.get("requirements") or []):
                if str(br.get("id")) == rid:
                    text = str(br.get("text") or "")
                    break
        if text:
            lines.append(f"- Requirement: {text}")
        lines.append(f"- Owner: `{r.get('owner','')}`")
        reason = str(r.get("reason") or "").strip()
        if reason:
            lines.append(f"- Reason: {reason}")
        lim = str(r.get("limitations") or "").strip()
        if lim:
            lines.append(f"- Limitations: {lim}")
        rprops = by_req.get(rid, [])
        if rprops:
            lines.append("- Properties:")
            for p in rprops:
                pid = p.get("id","")
                role = p.get("role","")
                kind = p.get("kind","")
                expr = p.get("expr") or p.get("trigger") or p.get("signal") or ""
                lines.append(f"  - `{pid}` ({role}, {kind}): `{expr}`")
                if p.get("intent"):
                    lines.append(f"    - intent: {p.get('intent')}")
        else:
            lines.append("- Properties: (none)")
        ev = r.get("evidence") or {}
        if ev.get("quote"):
            lines.append(f"- Evidence: {ev.get('section','')} — \"{ev.get('quote')}\"")
        lines.append("")
    if validation and (validation.errors or validation.warnings):
        lines.append("## Validation issues")
        lines.append("")
        for e in validation.errors:
            lines.append(f"- ERROR {e}")
        for w in validation.warnings:
            lines.append(f"- WARN {w}")
        lines.append("")
    return "\n".join(lines)


def write_contract_markdown(manifest: dict[str, Any], contract: dict[str, Any],
                            bundle: dict[str, Any] | None = None,
                            validation: Validation | None = None) -> Path:
    root = project_root(manifest)
    out = Path(manifest["_paths"]["reports"]) / "formal_contract.md"
    write_text(out, render_contract_markdown(contract, bundle, validation))
    return out


def validate_design(manifest: dict[str, Any], contract_path: Path | None = None,
                    strict: bool = False) -> tuple[Validation, dict[str, Any], dict[str, Any], dict[str, Any]]:
    contract, bundle, interface = load_contract(manifest, contract_path)
    result = validate_contract(manifest, contract, bundle, interface, strict=strict)
    try:
        write_contract_markdown(manifest, contract, bundle, result)
    except Exception:
        pass
    return result, contract, bundle, interface


if __name__ == "__main__":
    import argparse
    from fv_common import load_manifest

    ap = argparse.ArgumentParser(description="validate a formal SVA contract")
    ap.add_argument("--design", required=True)
    ap.add_argument("--contract")
    ap.add_argument("--strict", action="store_true")
    args = ap.parse_args()
    m = load_manifest(args.design)
    res, _c, _b, _i = validate_design(m, Path(args.contract) if args.contract else None, args.strict)
    for e in res.errors:
        print(f"ERROR {e}")
    for w in res.warnings:
        print(f"WARN  {w}")
    print(json.dumps(res.stats, indent=2))
    raise SystemExit(1 if res.errors else 0)
