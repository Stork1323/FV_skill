"""Mutation testing of the SVA: would the properties catch a bug?

A PASS only says the RTL satisfies the properties; it does not say the properties
constrain the design. ``fv.py mutate`` measures that: it makes small, deterministic
bug mutants of each verification target's own RTL module and runs the target's
passing assertions against every mutant (bounded check, short budget). A mutant is
*killed* when an assertion FAILs on it. The kill rate per target, the property that
killed each mutant, and the list of survivors (each one a candidate missing
property) go to ``formal/reports/mutation.{json,md}`` and into ``summary.md``.

Mutation results are a quality measure of the SVA, never verification evidence.
A survivor can also be an *equivalent* mutant (no observable change) - review it.

Operators (one change per mutant, inside the target module only):

* ``cond_neg``   ``if (c)``            -> ``if (!(c))``
* ``eq_flip``    ``a == b`` / ``a != b`` -> the other one
* ``arith``      ``a + b`` / ``a - b``   -> the other one
* ``const_flip`` ``1'b0`` / ``1'b1``     -> the other one (outside declarations)
* ``stuck_reg``  ``r <= expr;``        -> ``r <= r;``
* ``stuck_out``  ``assign o_x = expr;`` -> ``assign o_x = '0;``
* ``logic_swap`` ``a && b`` / ``a || b`` -> the other one
* ``rel_boundary`` ``<`` / ``<=`` / ``>`` / ``>=`` -> the same comparison with or without
  equality (never the non-blocking ``<=`` assignment, never a ``for`` header)
* ``const_off_by_one`` the constant a comparison tests, ``x == N`` -> ``x == N-1``
  (``N+1`` for 0; multi-bit literals and plain decimals)

The last three are the classic boundary and logic errors: a check that only looks at
"typical" values, or at one side of a boundary, lets them through.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    load_manifest,
    project_root,
    read_json,
    rel_to,
    sha256_file,
    source_files,
    write_json,
    write_text,
)

MUTATION_SCHEMA_VERSION = "1.0"
OPERATORS = ("cond_neg", "eq_flip", "arith", "const_flip", "stuck_reg", "stuck_out",
             "logic_swap", "rel_boundary", "const_off_by_one")
PASSING = ("PROVEN", "BMC_PASS")


# -- mutant generation ----------------------------------------------------------------------------

def _mask_comments(text: str) -> str:
    """Same length as `text`, with comments and strings blanked (positions stay valid)."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            out[i:j] = " " * (j - i)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            out[i:j] = [c if c == "\n" else " " for c in text[i:j]]
            i = j
        elif text[i] == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            out[i:j + 1] = " " * (min(j + 1, n) - i)
            i = j + 1
        else:
            i += 1
    return "".join(out)


def _match_paren(text: str, open_idx: int) -> int:
    depth = 0
    for k in range(open_idx, len(text)):
        if text[k] == "(":
            depth += 1
        elif text[k] == ")":
            depth -= 1
            if depth == 0:
                return k
    return -1


def module_span(text: str, module: str) -> tuple[int, int] | None:
    m = re.search(rf"\bmodule\s+{re.escape(module)}\b", text)
    if not m:
        return None
    e = re.search(r"\bendmodule\b", text[m.end():])
    return (m.start(), m.end() + (e.end() if e else len(text) - m.end()))


DECL_RE = re.compile(r"\s*(localparam|parameter|input|output|inout|logic|wire|reg|genvar|integer)\b")
# The written target of a non-blocking assignment, right before its `<=`.
NBA_LHS_RE = re.compile(r"(?:^|[;:)]|\bbegin|\belse)\s*([A-Za-z_][\w.]*(?:\s*\[[^\]]*\])*|\{[^}]*\})\s*$")
REL_RE = re.compile(r"(?<![<>=!-])(<=|>=|<|>)(?![<>=])")
LIT_RE = re.compile(r"(?:(\d+)\s*'\s*[sS]?([dDhHbBoO])\s*([0-9a-fA-F_]+)|(\d+))\b")
RADIX = {"d": 10, "h": 16, "b": 2, "o": 8}


def _line_prefix(body: str, pos: int) -> tuple[str, str]:
    """(text of the line before `pos`, the whole line)."""
    start = body.rfind("\n", 0, pos) + 1
    end = body.find("\n", pos)
    return body[start:pos], body[start: end if end >= 0 else len(body)]


def _skip_relation(body: str, pos: int, op: str) -> bool:
    prefix, line = _line_prefix(body, pos)
    if DECL_RE.match(line) or re.search(r"\bfor\s*\(", prefix):
        return True
    return op == "<=" and bool(NBA_LHS_RE.search(prefix))


def _off_by_one(lit: re.Match) -> str | None:
    if lit.group(4) is not None:                       # plain decimal
        v = int(lit.group(4))
        return str(v - 1 if v else v + 1)
    width, radix, digits = int(lit.group(1)), lit.group(2).lower(), lit.group(3).replace("_", "")
    if width < 2:
        return None                                    # const_flip covers one-bit literals
    try:
        v = int(digits, RADIX[radix])
    except ValueError:
        return None
    nv = v - 1 if v else v + 1
    if nv >= (1 << width):
        return None
    return f"{width}'d{nv}"


def candidates(text: str, module: str) -> list[dict[str, Any]]:
    """Every mutation site of `module` in `text` (deterministic order)."""
    span = module_span(text, module)
    if not span:
        return []
    masked = _mask_comments(text)
    lo, hi = span
    # Skip the header (parameters/ports): mutate the body only.
    hdr = re.search(r"\)\s*;", masked[lo:hi])
    body_lo = lo + (hdr.end() if hdr else 0)
    body = masked[body_lo:hi]
    out: list[dict[str, Any]] = []

    def add(op: str, start: int, end: int, new: str) -> None:
        a, b = body_lo + start, body_lo + end
        out.append({"op": op, "start": a, "end": b, "old": text[a:b], "new": new,
                    "line": text.count("\n", 0, a) + 1})

    for m in re.finditer(r"\bif\s*\(", body):
        o = m.end() - 1
        c = _match_paren(body, o)
        if c > o:
            cond = text[body_lo + o + 1: body_lo + c]
            if re.search(r"(?i)\b\w*(rst|reset)\w*\b", cond):
                continue       # an inverted reset branch is not synthesizable RTL, only noise
            add("cond_neg", o, c + 1, f"(!({cond}))")
    for m in re.finditer(r"(?<![=!<>])(==|!=)(?!=)", body):
        add("eq_flip", m.start(), m.end(), "!=" if m.group(1) == "==" else "==")
    for m in re.finditer(r"(?<=[\w\)\]])\s*([+-])\s*(?=[\w\(\'])", body):
        if body[max(0, m.start() - 1):m.start()].isalpha() and body[m.start():m.start() + 1] == "-":
            continue
        add("arith", m.start(1), m.end(1), "-" if m.group(1) == "+" else "+")
    for m in re.finditer(r"1'b([01])\b", body):
        line_start = body.rfind("\n", 0, m.start()) + 1
        line = body[line_start: body.find("\n", m.start()) if body.find("\n", m.start()) > 0 else len(body)]
        if re.match(r"\s*(localparam|parameter|input|output|logic|wire|reg)\b", line):
            continue
        add("const_flip", m.start(), m.end(), "1'b0" if m.group(1) == "1" else "1'b1")
    for m in re.finditer(r"(?m)^(\s*)([A-Za-z_][\w]*)(\s*<=\s*)([^;]+);", body):
        lhs, rhs = m.group(2), m.group(4).strip()
        if rhs == lhs or lhs in ("if", "else"):
            continue
        add("stuck_reg", m.start(4), m.end(4), lhs)
    for m in re.finditer(r"\bassign\s+(o_[\w]*)\s*=\s*([^;]+);", body):
        add("stuck_out", m.start(2), m.end(2), "'0")
    for m in re.finditer(r"&&|\|\|", body):
        if not DECL_RE.match(_line_prefix(body, m.start())[1]):
            add("logic_swap", m.start(), m.end(), "||" if m.group(0) == "&&" else "&&")
    for m in REL_RE.finditer(body):
        op = m.group(1)
        if _skip_relation(body, m.start(), op):
            continue
        add("rel_boundary", m.start(), m.end(), {"<": "<=", "<=": "<", ">": ">=", ">=": ">"}[op])
    for m in re.finditer(r"(?<![<>=!-])(==|!=|<=|>=|<|>)(?![<>=])\s*", body):
        if _skip_relation(body, m.start(), m.group(1)):
            continue
        lit = LIT_RE.match(body, m.end())
        if not lit or (lit.end() < len(body) and re.match(r"[\w'.\[]", body[lit.end()])):
            continue                                   # a literal, not the start of an expression
        new = _off_by_one(lit)
        if new is not None:
            add("const_off_by_one", lit.start(), lit.end(), new)
    return out


def select(cands: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Round-robin over operators, evenly spaced within each, so a small budget still
    samples every kind of mutation across the whole module."""
    by: dict[str, list[dict[str, Any]]] = {op: [c for c in cands if c["op"] == op] for op in OPERATORS}
    for op, lst in by.items():
        if lst:
            k = max(1, len(lst) // max(1, -(-limit // max(1, sum(1 for x in by.values() if x)))))
            by[op] = lst[::k] if len(lst) > k else lst
    picked: list[dict[str, Any]] = []
    while len(picked) < limit and any(by.values()):
        for op in OPERATORS:
            if by[op] and len(picked) < limit:
                picked.append(by[op].pop(0))
    return picked


# -- running ---------------------------------------------------------------------------------------

LIBRARY_CELL_RE = re.compile(r"(?i)^(vlsit_cell_|.*_cell_sync|.*_tie[hl]?$|.*sram|.*_ram_macro)")


def hierarchy(manifest: dict[str, Any], top: str) -> list[str]:
    """`top` and every module instantiated under it (from the RTL inventory)."""
    from fv_analysis import rtl_modules
    try:
        mods = {m["module"]: m for m in rtl_modules(manifest)}
    except FvError:
        return [top]
    out, stack = [], [top]
    while stack:
        cur = stack.pop()
        if cur in out or (cur != top and LIBRARY_CELL_RE.match(cur)):
            continue
        out.append(cur)
        stack.extend(sorted((mods.get(cur) or {}).get("submodules") or []))
    return out


def _module_file(tman: dict[str, Any], module: str) -> Path:
    for f in source_files(tman)["sources"]:
        try:
            if re.search(rf"\bmodule\s+{re.escape(module)}\b", Path(f).read_text(encoding="utf-8",
                                                                                 errors="replace")):
                return Path(f)
        except OSError:
            continue
    raise FvError(f"no RTL source defines module {module!r}")


def _mutant_project(tdir: Path, mdir: Path, tman: dict[str, Any], src: Path, mutated: str,
                    timeout_s: int) -> Path:
    """A copy of the target's engine project whose RTL has the mutated module file."""
    if mdir.exists():
        shutil.rmtree(mdir)
    (mdir / "formal").mkdir(parents=True)
    for sub in ("spec", "schemas"):
        if (tdir / "formal" / sub).is_dir():
            shutil.copytree(tdir / "formal" / sub, mdir / "formal" / sub)
    mfile = mdir / "rtl" / src.name
    write_text(mfile, mutated)
    srcs = source_files(tman)
    design = read_json(tdir / "formal" / "design.json")
    design["rtl"] = {"sources": [str(mfile) if Path(p) == src else str(p) for p in srcs["sources"]],
                     "defines": list(srcs.get("defines") or []),
                     "include_dirs": [str(d) for d in srcs.get("include_dirs") or []]}
    formal = dict(design.get("formal") or {})
    formal.update({"induction": False, "timeout_s": int(timeout_s), "artifacts": "concise", "jobs": 1})
    design["formal"] = formal
    tools_src = Path(tman["_paths"]["tools"])
    tools = read_json(tools_src) if tools_src.is_file() else {}
    for b in (tools.get("backends") or {}).values():
        if isinstance(b, dict):
            b["timeout_s"] = int(timeout_s)
            if b.get("kind") == "q3aformal":
                b["engine"] = "bmc"          # a bounded check is enough to kill a mutant
    write_json(mdir / "formal" / "tools.json", tools)
    paths = dict(design.get("paths") or {})
    paths["tools"] = str(mdir / "formal" / "tools.json")
    paths.pop("waveforms", None)
    design["paths"] = paths
    write_json(mdir / "formal" / "design.json", design)
    return mdir / "formal" / "design.json"


def mutate_target(manifest: dict[str, Any], tid: str, limit: int = 20, timeout_s: int = 60,
                  quiet: bool = False) -> dict[str, Any]:
    from fv_analysis import target_dir, target_results
    from fv_bundle import prepare
    from fv_render import render
    from fv_run import run_all
    tdir = target_dir(manifest, tid)
    tman = load_manifest(tdir / "formal" / "design.json")
    res, stale = target_results(manifest, tid)
    if res is None or stale:
        raise FvError(f"target {tid}: run it first (`analyze --run --target {tid}`); mutation needs "
                      "current results to know which assertions pass on the real RTL")
    killers = [p for p in res.get("properties") or []
               if p.get("role") == "assert" and not p.get("auto") and p.get("status") in PASSING]
    # Cheapest first: unbounded-proven, then bounded; ties by id.
    killers.sort(key=lambda p: (p.get("status") != "PROVEN", float(p.get("elapsed_s") or 0), str(p.get("id"))))
    module = str(tman.get("top"))
    # The target's properties cover its whole sub-hierarchy: mutate every module under
    # it, except library cells (synchronizers, ties, RAM models).
    files: dict[str, tuple[Path, str]] = {}
    cands: list[dict[str, Any]] = []
    for mod in hierarchy(manifest, module):
        try:
            f = _module_file(tman, mod)
        except FvError:
            continue
        txt = files.setdefault(str(f), (f, f.read_text(encoding="utf-8", errors="replace")))[1]
        for c in candidates(txt, mod):
            cands.append({**c, "module": mod, "file": str(f)})
    picked = select(cands, limit)
    doc: dict[str, Any] = {"target": tid, "module": module, "modules": sorted({c["module"] for c in cands}),
                           "contract_sha256": (res.get("contract") or {}).get("sha256"),
                           "assertions": [p["id"] for p in killers], "mutants": []}
    if not killers or not picked:
        doc["note"] = "no passing assertion" if not killers else "no mutation site found"
        return doc
    os.environ["FV_PREVIEW_RUN"] = "1"
    for n, c in enumerate(picked, 1):
        mid = f"M{n:03d}"
        src, text = files[c["file"]]
        mutated = text[:c["start"]] + c["new"] + text[c["end"]:]
        entry = {"id": mid, "module": c["module"], "file": c["file"], "op": c["op"], "line": c["line"],
                 "old": c["old"].strip()[:120],
                 "new": c["new"].strip()[:120], "status": "SURVIVED", "killed_by": None}
        t0 = time.time()
        mdir = tdir / "formal" / "build" / "mutation" / mid
        try:
            mpath = _mutant_project(tdir, mdir, tman, src, mutated, timeout_s)
            mman = load_manifest(mpath)
            prepare(mman, quiet=True)
            render(mman, None, None, quiet=True)
            ran = unknown = errors = 0
            for p in killers:
                r = run_all(mman, None, None, timeout_s, 1, False, properties=[p["id"]], quiet=True,
                            with_review=False, with_activation=False)
                st = next((x.get("status") for x in r.get("properties") or [] if x.get("id") == p["id"]), "")
                ran += 1
                if st == "FAIL":
                    entry["status"], entry["killed_by"] = "KILLED", p["id"]
                    break
                if st == "ERROR":
                    errors += 1
                    if ran == 1:
                        break        # the mutant does not elaborate: no point running the rest
                elif st in ("TIMEOUT", "UNKNOWN"):
                    unknown += 1
            if entry["status"] == "SURVIVED":
                if errors == ran:
                    entry["status"] = "INVALID"        # not a legal design: excluded from the rate
                elif errors + unknown == ran:
                    entry["status"] = "UNKNOWN"        # nothing decided within the budget
        except FvError as exc:
            entry["status"], entry["error"] = "INVALID", str(exc).splitlines()[0][:200]
        entry["elapsed_s"] = round(time.time() - t0, 1)
        doc["mutants"].append(entry)
        shutil.rmtree(mdir, ignore_errors=True)
        if not quiet:
            print(f"  {tid} {mid} {c['op']:<10} L{c['line']:<5} {entry['status']}"
                  + (f" by {entry['killed_by']}" if entry["killed_by"] else ""), flush=True)
    valid = [m for m in doc["mutants"] if m["status"] in ("KILLED", "SURVIVED")]
    doc["summary"] = {"mutants": len(doc["mutants"]), "valid": len(valid),
                      "killed": sum(1 for m in valid if m["status"] == "KILLED"),
                      "kill_rate": round(100.0 * sum(1 for m in valid if m["status"] == "KILLED")
                                         / len(valid), 1) if valid else None}
    return doc


def mutate(manifest: dict[str, Any], targets: list[str] | None = None, limit: int = 20,
           timeout_s: int = 60, quiet: bool = False) -> dict[str, Any]:
    from fv_analysis import load
    analysis = load(manifest)
    tids = [t["id"] for t in analysis.get("targets") or [] if not targets or t["id"] in targets]
    out = {"schema_version": MUTATION_SCHEMA_VERSION, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
           "budget": {"mutants_per_target": limit, "timeout_s": timeout_s}, "targets": []}
    reports = Path(manifest["_paths"]["reports"])
    prev = reports / "mutation.json"
    if targets and prev.is_file():
        try:
            out["targets"] = [t for t in read_json(prev).get("targets") or [] if t["target"] not in tids]
        except FvError:
            pass
    for tid in tids:
        if not quiet:
            print(f"mutate: target {tid}", flush=True)
        try:
            out["targets"].append(mutate_target(manifest, tid, limit, timeout_s, quiet))
        except FvError as exc:
            out["targets"].append({"target": tid, "error": str(exc)})
    valid = [m for t in out["targets"] for m in t.get("mutants") or [] if m["status"] in ("KILLED", "SURVIVED")]
    killed = sum(1 for m in valid if m["status"] == "KILLED")
    out["summary"] = {"valid": len(valid), "killed": killed,
                      "kill_rate": round(100.0 * killed / len(valid), 1) if valid else None}
    write_json(prev, out)
    write_text(reports / "mutation.md", markdown(out, project_root(manifest)))
    return out


def markdown(doc: dict[str, Any], root: Path) -> str:
    s = doc.get("summary") or {}
    rate = "-" if s.get("kill_rate") is None else f"{s['kill_rate']}%"
    out = ["# Mutation testing of the SVA", "",
           f"**Kill rate: {rate}** ({s.get('killed', 0)} of {s.get('valid', 0)} valid mutants killed). "
           "A mutant is a small deliberate bug in a target's own RTL; it is killed when one of the "
           "target's passing assertions fails on it. Each survivor is either a behaviour no property "
           "checks (add one) or an equivalent mutant (no observable change). This measures the SVA; "
           "it is not verification evidence.", "",
           "| Target | Module | Mutants | Valid | Killed | Kill rate |", "|---|---|---:|---:|---:|---:|"]
    for t in doc.get("targets") or []:
        if t.get("error"):
            out.append(f"| `{t['target']}` | - | - | - | - | {t['error'][:120]} |")
            continue
        ts = t.get("summary") or {}
        kr = "-" if ts.get("kill_rate") is None else f"{ts['kill_rate']}%"
        out.append(f"| `{t['target']}` | `{t.get('module')}` | {ts.get('mutants', 0)} | {ts.get('valid', 0)} | "
                   f"{ts.get('killed', 0)} | {kr} |")
    for t in doc.get("targets") or []:
        surv = [m for m in t.get("mutants") or [] if m["status"] == "SURVIVED"]
        if not surv:
            continue
        out += ["", f"## Survivors in `{t['target']}`", "",
                "| Mutant | Module | File:line | Operator | Original | Mutated |", "|---|---|---|---|---|---|"]
        for m in surv:
            out.append(f"| {m['id']} | `{m.get('module')}` | {Path(str(m.get('file') or '')).name}:{m['line']} | "
                       f"{m['op']} | `{m['old']}` | `{m['new']}` |")
    out.append("")
    return "\n".join(out)
