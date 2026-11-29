"""Specification analysis: which spec points become SVA, which do not, and why.

The single LLM-authored artifact is ``formal/spec/spec_analysis.json``.  It
classifies every point of the specification (feature, requirement, assertion,
coverage item, invariant, normative statement) as formalizable, partially
formalizable or not formalizable, with a reason and, when something is missing,
what information is needed and who must supply it (spec, RTL or engineer).
Formalizable points carry their SVA properties and the verification *target*
(the top module or a sub-module) whose ports and spec-model registers the
properties use.

Everything else is deterministic:

* ``inventory``  - every ID-defined spec point and normative sentence, so no
  point is silently skipped;
* ``validate``   - schema, verbatim evidence inside the cited lines, inventory
  coverage, target/property consistency;
* ``build``      - one ordinary engine project per target under
  ``formal/targets/<id>/`` (design.json, generated requirements, contract),
  validated by the existing contract validator and rendered to SVA;
* ``reports``    - the two human-review reports:
  ``formal/reports/formalizability.{json,md}`` and
  ``formal/reports/sva_catalog.{json,md}``.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    load_manifest,
    normalize_text,
    output_root,
    project_root,
    read_json,
    rel_to,
    resolve_path,
    sha256_file,
    write_json,
    write_text,
)

ANALYSIS_SCHEMA_VERSION = "2.0"
KINDS = ("feature", "requirement", "assertion", "coverage", "invariant", "statement", "assumption")
VERDICTS = ("formalizable", "partially_formalizable", "not_formalizable")
REASON_CLASSES = (
    "behavioral",            # formalizable functional behaviour
    "structural",            # widths, hierarchy, elaboration facts
    "elaboration_parameter", # other parameter values / configuration matrix
    "software_process",      # programming sequences, firmware obligations
    "integration",           # SoC routing, external components
    "performance_physical",  # frequency, area, power, timing closure
    "cdc_metastability",     # metastability, MTBF, CDC structure
    "liveness_unbounded",    # eventuality without a bound
    "missing_information",   # the spec/RTL does not say enough
    "ambiguous",             # more than one reading changes the check
    "needs_model",           # needs a scoreboard/model beyond the current properties
    "not_observable",        # the behaviour is not visible at the chosen target
    "out_of_scope",          # deliberately excluded
)
MISSING_FROM = ("spec", "rtl", "engineer")
DEFAULT_ID_PREFIXES = ("REQ", "FEAT", "SVA", "COV", "ASSERT", "PROP", "INV")
NORMATIVE_RE = re.compile(r"\b(shall|must)\b", re.I)
ID_TOKEN_RE = r"[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d+[A-Z]?"


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def analysis_path(manifest: dict[str, Any]) -> Path:
    return project_root(manifest) / "formal" / "spec" / "spec_analysis.json"


def is_analysis_project(manifest: dict[str, Any]) -> bool:
    return analysis_path(manifest).is_file()


def spec_path(manifest: dict[str, Any]) -> Path:
    spec = manifest.get("spec") or {}
    raw = spec.get("markdown") or spec.get("markdown_path")
    if not raw:
        raise FvError("design.json has no spec.markdown; point it at the specification")
    p = resolve_path(project_root(manifest), raw)
    if not p.is_file():
        raise FvError(f"specification not found: {p}")
    return p


# -- inventory ------------------------------------------------------------------------------------

def _headings(lines: list[str]) -> list[tuple[int, str]]:
    out = []
    in_code = False
    for i, line in enumerate(lines, 1):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m and not in_code:
            out.append((i, m.group(2).strip()))
    return out


def section_of(lines: list[str], line_no: int) -> str:
    sec = ""
    for i, text in _headings(lines):
        if i <= line_no:
            sec = text
        else:
            break
    return sec


def inventory(spec_text: str, prefixes: tuple[str, ...] = DEFAULT_ID_PREFIXES) -> list[dict[str, Any]]:
    """Every spec point the analysis must account for.

    * ``defined``: an ID (``REQ-CNT-001``, ``FEAT-002``, ``SVA-003``, ...) that is
      the first cell of a table row or starts a bullet/heading - it must appear
      in ``spec_ids`` of at least one analysis item;
    * ``invariant``: a bullet under a heading that contains "invariant";
    * ``normative``: any other line with ``shall``/``must`` outside tables that
      define IDs - reported when no item cites its line.
    """
    lines = spec_text.splitlines()
    pref = "|".join(re.escape(p) for p in prefixes)
    row_re = re.compile(rf"^\|\s*`?((?:{pref})-[A-Z0-9-]*\d+[A-Z]?)`?\s*\|")
    bullet_re = re.compile(rf"^\s*(?:[-*]|\d+\.)\s+\**`?((?:{pref})-[A-Z0-9-]*\d+[A-Z]?)`?\**[\s:.,]")
    head_re = re.compile(rf"^#{{1,6}}\s+`?((?:{pref})-[A-Z0-9-]*\d+[A-Z]?)`?\b")
    points: list[dict[str, Any]] = []
    seen: set[str] = set()
    in_code = False
    current_heading = ""
    for i, line in enumerate(lines, 1):
        s = line.rstrip()
        if s.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        hm = re.match(r"^(#{1,6})\s+(.*)$", s)
        if hm:
            current_heading = hm.group(2)
        m = row_re.match(s) or bullet_re.match(s) or head_re.match(s)
        if m:
            pid = m.group(1)
            if pid not in seen:
                seen.add(pid)
                prefix = pid.split("-")[0]
                kind = {"FEAT": "feature", "SVA": "assertion", "ASSERT": "assertion",
                        "PROP": "assertion", "COV": "coverage", "INV": "invariant"}.get(prefix, "requirement")
                cells = [c.strip() for c in s.strip().strip("|").split("|")]
                text = cells[1] if len(cells) > 1 and s.lstrip().startswith("|") else s.strip()
                points.append({"id": pid, "class": "defined", "kind": kind, "line": i,
                               "section": section_of(lines, i), "text": text[:400]})
            continue
        if re.search(r"invariant", current_heading, re.I) and re.match(r"^\s*[-*]\s+\S", s):
            pid = f"INV-L{i}"
            points.append({"id": pid, "class": "invariant", "kind": "invariant", "line": i,
                           "section": section_of(lines, i), "text": s.strip()[2:].strip()[:400]})
            continue
        if NORMATIVE_RE.search(s) and not s.lstrip().startswith("|") and not s.startswith("---"):
            points.append({"id": f"NS-L{i}", "class": "normative", "kind": "statement", "line": i,
                           "section": section_of(lines, i), "text": s.strip()[:400]})
        elif NORMATIVE_RE.search(s) and s.lstrip().startswith("|"):
            # Table rows with shall/must but no defined ID (e.g. port or case tables).
            points.append({"id": f"NS-L{i}", "class": "normative", "kind": "statement", "line": i,
                           "section": section_of(lines, i), "text": s.strip()[:400]})
    return points


# -- validation -----------------------------------------------------------------------------------

def _line_range(raw: Any) -> tuple[int, int] | None:
    m = re.match(r"^\s*L?(\d+)(?:\s*[-\u2013]\s*L?(\d+))?\s*$", str(raw or ""), re.I)
    if not m:
        return None
    a = int(m.group(1))
    b = int(m.group(2) or a)
    return (a, b) if a <= b else None


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", normalize_text(text).replace("\\|", "|")).strip()


class Result:
    def __init__(self) -> None:
        self.errors: list[dict[str, str]] = []
        self.warnings: list[dict[str, str]] = []

    def error(self, code: str, where: str, msg: str) -> None:
        self.errors.append({"code": code, "where": where, "message": msg})

    def warn(self, code: str, where: str, msg: str) -> None:
        self.warnings.append({"code": code, "where": where, "message": msg})

    @property
    def ok(self) -> bool:
        return not self.errors


def item_targets(item: dict[str, Any]) -> list[str]:
    ts = [str(p.get("target") or item.get("target") or "") for p in item.get("properties") or []]
    return sorted({t for t in ts if t})


def validate(manifest: dict[str, Any], analysis: dict[str, Any] | None = None) -> tuple[Result, dict[str, Any]]:
    res = Result()
    analysis = analysis if analysis is not None else load(manifest)
    spath = spec_path(manifest)
    spec_text = spath.read_text(encoding="utf-8")
    lines = spec_text.splitlines()
    if str(analysis.get("schema_version")) != ANALYSIS_SCHEMA_VERSION:
        res.error("SCHEMA", "schema_version", f"must be {ANALYSIS_SCHEMA_VERSION!r}")

    # targets ---------------------------------------------------------------------------------
    targets = analysis.get("targets") or []
    tids: dict[str, dict[str, Any]] = {}
    for i, t in enumerate(targets):
        where = f"targets[{i}]"
        if not isinstance(t, dict) or not t.get("id") or not t.get("module"):
            res.error("TARGET", where, "each target needs `id` and `module`")
            continue
        if not re.match(r"^[a-z][a-z0-9_]*$", str(t["id"])):
            res.error("TARGET", where, "target id must be lowercase [a-z0-9_]")
        if t["id"] in tids:
            res.error("TARGET", where, f"duplicate target id {t['id']!r}")
        tids[str(t["id"])] = t
        if not t.get("clock") or not t.get("reset"):
            res.error("TARGET", where, "target needs `clock` and `reset` (the module's own ports)")
        if not str(t.get("description") or "").strip():
            res.warn("TARGET", where, "describe why this module is a verification target")

    from fv_tools import BackendUnavailable
    try:
        mods = rtl_modules(manifest)
    except BackendUnavailable:
        raise
    except FvError as exc:
        mods = []
        res.error("RTL", "rtl", f"RTL does not elaborate: {exc}")
    allowed = set((manifest.get("formal") or {}).get("allow_blackboxes") or [])
    for tid, t in tids.items():
        bb = [b for b in undefined_modules(mods, str(t["module"])) if b not in allowed] if mods else []
        if bb:
            res.error("BLACKBOX", f"target {tid}",
                      f"{t['module']} instantiates modules with no RTL ({', '.join(bb)}); their outputs "
                      "would be unconstrained and proofs through them meaningless. Add their models to "
                      "design.json rtl.sources (or list them in formal.allow_blackboxes with a reason)")
        if mods and not any(m["module"] == t["module"] for m in mods):
            res.error("TARGET", f"target {tid}", f"module {t['module']!r} is not in the elaborated RTL "
                      f"under {manifest.get('top')}")

    # items ------------------------------------------------------------------------------------
    items = analysis.get("items") or []
    if not items:
        res.error("ITEMS", "items", "the analysis has no items")
    ids: set[str] = set()
    pids: set[str] = set()
    covered_ids: set[str] = set()
    covered_lines: set[int] = set()
    for i, it in enumerate(items):
        where = f"items[{i}]" + (f" ({it.get('id')})" if isinstance(it, dict) and it.get("id") else "")
        if not isinstance(it, dict):
            res.error("ITEM", where, "item must be an object")
            continue
        iid = str(it.get("id") or "")
        if not re.match(r"^[A-Za-z][A-Za-z0-9_.-]*$", iid):
            res.error("ITEM_ID", where, "id must look like REQ-CNT-001 / FEAT-002 / F01 / SP-010")
        if iid in ids:
            res.error("ITEM_ID", where, f"duplicate item id {iid!r}")
        ids.add(iid)
        if it.get("kind") not in KINDS:
            res.error("ITEM_KIND", where, f"kind must be one of {', '.join(KINDS)}")
        verdict = it.get("verdict")
        if verdict not in VERDICTS:
            res.error("VERDICT", where, f"verdict must be one of {', '.join(VERDICTS)}")
        if len(str(it.get("reason") or "").strip()) < 20:
            res.error("REASON", where, "reason must explain the verdict (>= 20 characters)")
        rc = it.get("reason_class")
        if rc not in REASON_CLASSES:
            res.error("REASON_CLASS", where, f"reason_class must be one of {', '.join(REASON_CLASSES)}")
        missing = it.get("missing") or []
        if verdict in ("partially_formalizable", "not_formalizable") and rc not in (
                "structural", "performance_physical", "out_of_scope", "software_process",
                "integration") and not missing:
            res.error("MISSING", where, "say what information is missing and who must supply it "
                      "(missing: [{info, from: spec|rtl|engineer, recommendation}])")
        for j, m in enumerate(missing):
            if not isinstance(m, dict) or m.get("from") not in MISSING_FROM or \
                    not str(m.get("info") or "").strip() or not str(m.get("recommendation") or "").strip():
                res.error("MISSING", f"{where}.missing[{j}]",
                          "needs `info`, `from` (spec|rtl|engineer) and `recommendation`")
        for sid in it.get("spec_ids") or []:
            covered_ids.add(str(sid))
        for j, f in enumerate(it.get("findings") or []):
            if not isinstance(f, dict) or f.get("owner") not in MISSING_FROM or \
                    not str(f.get("finding") or "").strip():
                res.error("FINDING", f"{where}.findings[{j}]",
                          "needs `finding`, `owner` (spec|rtl|engineer) and optionally `property`")
        # evidence
        rng = _line_range(it.get("source"))
        quote = str(it.get("quote") or "")
        if not rng:
            res.error("SOURCE", where, "source must be L<n> or L<n>-L<m> in the specification")
        elif rng[1] > len(lines):
            res.error("SOURCE", where, f"source {it.get('source')} is beyond the end of the spec")
        else:
            covered_lines.update(range(rng[0], rng[1] + 1))
            window = _norm(" ".join(lines[rng[0] - 1:rng[1]]))
            if len(quote.strip()) < 10:
                res.error("QUOTE", where, "quote must be a verbatim excerpt (>= 10 characters)")
            elif _norm(quote) not in window:
                res.error("QUOTE", where, f"quote is not verbatim inside {it.get('source')}")
        # properties
        props = it.get("properties") or []
        covered_by = it.get("covered_by") or []
        if verdict in ("formalizable", "partially_formalizable") and not props and not covered_by:
            res.error("PROPERTIES", where, f"a {verdict} item needs properties, or `covered_by` "
                      "naming the properties of other items that check it")
        if verdict == "not_formalizable" and (props or covered_by):
            res.error("PROPERTIES", where, "a not_formalizable item must not carry properties")
        if verdict == "formalizable" and missing:
            res.warn("MISSING", where, "formalizable item lists missing information; is it partial?")
        for j, p in enumerate(props):
            pw = f"{where}.properties[{j}]"
            if not isinstance(p, dict):
                res.error("PROPERTY", pw, "property must be an object")
                continue
            pid = str(p.get("id") or "")
            if not pid:
                res.error("PROPERTY", pw, "property needs an id")
            elif pid in pids:
                res.error("PROPERTY", pw, f"duplicate property id {pid!r}")
            pids.add(pid)
            tgt = str(p.get("target") or it.get("target") or "")
            if tgt not in tids:
                res.error("PROPERTY_TARGET", pw, f"target {tgt!r} is not declared in `targets`")
            if p.get("req") and p.get("req") != iid:
                res.error("PROPERTY", pw, "property `req` is filled automatically; omit it")

    for i, it in enumerate(items):
        for ref in (it.get("covered_by") or []) if isinstance(it, dict) else []:
            if str(ref) not in pids:
                res.error("COVERED_BY", f"items[{i}] ({it.get('id')})",
                          f"covered_by names unknown property {ref!r}")

    # inventory coverage ------------------------------------------------------------------------
    prefixes = tuple((analysis.get("inventory") or {}).get("id_prefixes") or DEFAULT_ID_PREFIXES)
    inv = inventory(spec_text, prefixes)
    missing_defined = [p for p in inv if p["class"] == "defined" and p["id"] not in covered_ids]
    for p in missing_defined:
        res.error("INVENTORY", p["id"], f"spec point {p['id']} (L{p['line']}) is not analyzed; "
                  "add an item whose spec_ids includes it")
    unanalyzed = [p for p in inv if p["class"] in ("normative", "invariant")
                  and p["line"] not in covered_lines and p["id"] not in covered_ids]
    for p in unanalyzed:
        res.warn("INVENTORY_NORMATIVE", f"L{p['line']}",
                 f"normative statement not cited by any item: {p['text'][:120]}")
    return res, {"inventory": inv, "unanalyzed": unanalyzed, "spec_lines": lines}


def load(manifest: dict[str, Any]) -> dict[str, Any]:
    path = analysis_path(manifest)
    if not path.is_file():
        raise FvError(f"spec analysis not found: {path}; run `fv.py analyze --scaffold` and "
                      "fill it using prompts/analyze.md")
    data = read_json(path)
    if not isinstance(data, dict):
        raise FvError(f"{path}: must be a JSON object")
    return data


# -- scaffold -------------------------------------------------------------------------------------

def _rtl_modules_fallback(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Best-effort regex parser when Yosys frontend cannot elaborate the RTL."""
    from fv_common import source_files
    src = source_files(manifest)
    mods = []
    seen: set[str] = set()
    mod_re = re.compile(r'^\s*module\s+([A-Za-z_]\w*)', re.M)
    port_re = re.compile(
        r'^\s*(input|output|inout)\s+'
        r'(?:logic|wire|reg|bit|signed|unsigned|integer|\w+(?:::\w+)?)'
        r'(?:\s*\[[^\]]+\])?\s*'
        r'(?:logic|wire|reg|bit|signed|unsigned|\w+(?:::\w+)?)?'
        r'(?:\s*\[[^\]]+\])?\s*'
        r'([A-Za-z_]\w*)', re.M)
    param_re = re.compile(r'^\s*parameter\b[^\n;]*?\b([A-Za-z_]\w*)\s*=', re.M)
    for sp in src["sources"]:
        try:
            txt = Path(sp).read_text(encoding='utf-8', errors='ignore')
        except Exception:
            continue
        for mm in mod_re.finditer(txt):
            name = mm.group(1)
            if name in seen:
                continue
            # rough block: from module to next 'endmodule'
            rest = txt[mm.start():]
            end = re.search(r'^\s*endmodule\b', rest, re.M)
            block = rest[:end.start()] if end else rest[:8000]
            ports = []
            for pm in port_re.finditer(block):
                ports.append({"name": pm.group(2), "direction": pm.group(1), "width": 1})
            params = list(dict.fromkeys(param_re.findall(block)))
            # submodules: crude - lines like '  type inst (...' or 'module_name #(...) inst ('
            subs = []
            for sm in re.finditer(r'^\s*([A-Za-z_]\w*)\s*(?:#\s*\(|[A-Za-z_]\w*\s*\()', block, re.M):
                t = sm.group(1)
                if t not in {'module','if','for','case','unique','always_ff','always_comb','always','assign','begin','end','else','initial','import','logic','wire','reg','input','output','inout','parameter','localparam','generate','genvar','return','assert','cover','property'}:
                    pass
            mods.append({"module": name, "ports": ports, "submodules": [],
                         "parameters": params, "blackbox": False, "undefined_submodules": []})
            seen.add(name)
    defined = {m["module"] for m in mods}
    return mods


def rtl_modules(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Every module of the RTL with its ports and parameters (target candidates)."""
    from fv_tools import frontend_name
    if frontend_name(manifest) == "q3aformal":
        from fv_q3a_frontend import modules
        return modules(manifest)
    return yosys_rtl_modules(manifest)


def yosys_rtl_modules(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Module inventory read with Yosys (frontend = yosys)."""
    from fv_common import run_cmd, source_files, which_yosys
    src = source_files(manifest)
    out_json = Path(manifest["_paths"]["build"]) / "analysis" / "modules.json"
    out_json.parent.mkdir(parents=True, exist_ok=True)

    def q(p: Any) -> str:
        s = str(p)
        return f'"{s}"' if any(c.isspace() for c in s) else s
    parts = ["read_verilog -formal -sv -DSYNTHESIS -DVLSIT_SYNTHESIS"]
    parts += [f"-I{q(i)}" for i in src["include_dirs"]] + [f"-D{d}" for d in src["defines"]]
    parts += [q(s) for s in src["sources"]]
    script = " ".join(parts) + f"; hierarchy -top {manifest.get('top')}; proc; write_json -noscopeinfo {q(out_json)}"
    res = run_cmd([which_yosys(), "-p", script], cwd=out_json.parent, timeout_s=300)
    if not out_json.is_file():
        try:
            return _rtl_modules_fallback(manifest)
        except Exception:
            raise FvError("Yosys could not elaborate the RTL to list modules:\n" + res["output"][-2000:])
    mods = []
    data = read_json(out_json)
    def base(n: str) -> str:
        m = re.match(r"^\$paramod(?:\$[0-9a-fA-F]+)?\\([^\\]+)", n)
        return m.group(1) if m else n

    seen_mods: set[str] = set()
    for name, mod in sorted((data.get("modules") or {}).items()):
        clean = base(name)
        if clean.startswith("$") or clean in seen_mods:
            continue
        seen_mods.add(clean)
        ports = [{"name": n, "direction": p.get("direction"), "width": len(p.get("bits") or [])}
                 for n, p in (mod.get("ports") or {}).items()]
        cells = [c.get("type") for c in (mod.get("cells") or {}).values()]
        subs = sorted({base(c) for c in cells if c and not base(c).startswith("$")})
        mods.append({"module": clean, "ports": ports, "submodules": subs,
                     "parameters": sorted((mod.get("parameter_default_values") or {}).keys()),
                     "blackbox": bool((mod.get("attributes") or {}).get("blackbox"))})
    defined = {m["module"] for m in mods if not m["blackbox"]}
    for m in mods:
        m["undefined_submodules"] = [x for x in m["submodules"] if x not in defined]
    return mods


def undefined_modules(mods: list[dict[str, Any]], top: str) -> list[str]:
    """Modules instantiated under `top` with no RTL (black boxes)."""
    by = {m["module"]: m for m in mods}
    seen, out, stack = set(), set(), [top]
    while stack:
        cur = stack.pop()
        if cur in seen:
            continue
        seen.add(cur)
        m = by.get(cur)
        if not m or m.get("blackbox"):
            if cur != top:
                out.add(cur)
            continue
        for sub in m.get("submodules") or []:
            stack.append(sub)
    return sorted(out)


def scaffold(manifest: dict[str, Any], force: bool = False) -> Path:
    """Write a skeleton spec_analysis.json with every inventory point pre-listed."""
    path = analysis_path(manifest)
    if path.is_file() and not force:
        raise FvError(f"{path} exists; pass --force to overwrite the scaffold")
    spath = spec_path(manifest)
    text = spath.read_text(encoding="utf-8")
    inv = inventory(text)
    try:
        modules = rtl_modules(manifest)
    except FvError:
        modules = []
    write_json(output_root(manifest) / "formal" / "spec" / "rtl_modules.json",
               {"schema_version": "1.0", "modules": modules})
    lines = text.splitlines()
    items = []
    for p in inv:
        if p["class"] != "defined":
            continue
        items.append({
            "id": p["id"], "kind": p["kind"], "spec_ids": [p["id"]], "feature": "",
            "source": f"L{p['line']}", "quote": "TODO: verbatim excerpt from the cited line",
            "statement": p["text"], "verdict": "TODO", "reason": "TODO", "reason_class": "TODO",
            "missing": [], "target": "", "properties": [],
        })
    doc = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "design": {"name": manifest.get("name"), "top": manifest.get("top"),
                   "spec": rel_to(project_root(manifest), spath),
                   "spec_sha256": sha256_file(spath)},
        "targets": [{"id": "top", "module": manifest.get("top"),
                     "clock": manifest.get("clock"), "reset": manifest.get("reset"),
                     "parameters": manifest.get("parameters") or {}, "models": [],
                     "description": "Top-level integration properties (ports of the IP)."}],
        "items": items,
        "_inventory_note": (f"{len(items)} ID-defined points pre-listed; "
                            f"{sum(1 for p in inv if p['class'] != 'defined')} normative "
                            "statements/invariants are listed in formal/spec/spec_points.md. "
                            "Delete this key when done."),
    }
    write_json(path, doc)
    md = ["# Spec points to analyze", "",
          f"Spec: `{rel_to(project_root(manifest), spath)}`", "",
          "| ID | Class | Kind | Line | Section | Text |", "|---|---|---|---:|---|---|"]
    for p in inv:
        md.append(f"| `{p['id']}` | {p['class']} | {p['kind']} | {p['line']} | "
                  f"{p['section'][:40]} | {p['text'][:140].replace('|', '/')} |")
    md += ["", "## RTL modules (verification target candidates)", ""]
    for m in modules:
        ports = ", ".join(f"{p['direction'][0]}:{p['name']}[{p['width']}]" for p in m["ports"])
        md.append(f"- `{m['module']}` ({len(m['ports'])} ports; submodules: "
                  f"{', '.join(m['submodules']) or '-'}): {ports[:600]}")
    write_text(output_root(manifest) / "formal" / "spec" / "spec_points.md", "\n".join(md) + "\n")
    return path


# -- per-target engine projects -------------------------------------------------------------------

def target_dir(manifest: dict[str, Any], tid: str) -> Path:
    return output_root(manifest) / "formal" / "targets" / tid


def _abs(manifest: dict[str, Any], raw: Any) -> str:
    return str(resolve_path(project_root(manifest), raw))


def _target_manifest_doc(manifest: dict[str, Any], analysis: dict[str, Any],
                         t: dict[str, Any]) -> dict[str, Any]:
    rtl = dict(manifest.get("rtl") or {})
    for key in ("filelist",):
        if rtl.get(key):
            rtl[key] = _abs(manifest, rtl[key])
    if rtl.get("sources"):
        rtl["sources"] = [_abs(manifest, s) for s in rtl["sources"]]
    for key in ("include_dirs",):
        if rtl.get(key):
            rtl[key] = [_abs(manifest, s) for s in rtl[key]]
    formal = dict(manifest.get("formal") or {})
    formal["backend"] = formal.get("backend", "auto")
    if t.get("depth"):
        formal["depth"] = int(t["depth"])
    doc = {
        "schema_version": "1.0",
        "name": f"{manifest.get('name') or manifest.get('top')}:{t['id']}",
        "top": t["module"],
        "spec": {"markdown": str(spec_path(manifest))},
        "rtl": rtl,
        "clock": t.get("clock"),
        "reset": t.get("reset"),
        "parameters": t.get("parameters") or {},
        "formal": formal,
        "generated_by": "formal-sva/fv_analysis.py",
    }
    for key in ("clocks", "resets"):
        if t.get(key):
            doc[key] = t[key]
    return doc


def _features(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    feats: dict[str, dict[str, Any]] = {}
    for it in analysis.get("items") or []:
        if it.get("kind") == "feature":
            feats[str(it["id"])] = {"id": str(it["id"]), "class": it.get("feature_class") or "Mandatory",
                                    "text": it.get("statement") or it.get("quote") or "",
                                    "source": it.get("source") or ""}
    for it in analysis.get("items") or []:
        f = str(it.get("feature") or "")
        if f and f not in feats:
            feats[f] = {"id": f, "class": "Mandatory", "text": f, "source": ""}
    if not feats:
        feats["F-GEN"] = {"id": "F-GEN", "class": "Mandatory", "text": "General", "source": ""}
    return list(feats.values())


def engine_req_id(iid: str) -> str:
    """Requirement id usable by the engine's requirement parser."""
    return iid if re.match(r"^[A-Za-z][A-Za-z0-9_]*[-_][A-Za-z0-9_.-]+$", iid) else f"SP-{iid}"


def build_target(manifest: dict[str, Any], analysis: dict[str, Any], t: dict[str, Any],
                 spec_lines: list[str], quiet: bool = True) -> dict[str, Any]:
    """Generate and validate the engine project of one target; render its SVA."""
    from fv_extract import _markdown
    tdir = target_dir(manifest, t["id"])
    (tdir / "formal" / "spec").mkdir(parents=True, exist_ok=True)
    (tdir / "formal" / "schemas").mkdir(parents=True, exist_ok=True)
    tdesign = tdir / "formal" / "design.json"
    write_json(tdesign, _target_manifest_doc(manifest, analysis, t))
    tools_src = Path(manifest["_paths"]["tools"])
    if tools_src.is_file():
        (tdir / "formal" / "tools.json").write_text(tools_src.read_text(encoding="utf-8"), encoding="utf-8")
    tman = load_manifest(tdesign)

    feats = _features(analysis)
    feat_ids = {f["id"] for f in feats}
    default_feature = next(iter(feat_ids))
    items = [it for it in analysis.get("items") or []
             if t["id"] in item_targets(it) and it.get("verdict") != "not_formalizable"]
    spath = spec_path(manifest)
    reqs = []
    for it in items:
        reqs.append({
            "id": engine_req_id(it["id"]), "title": (it.get("title") or it.get("statement") or it["id"])[:80],
            "feature": it.get("feature") if it.get("feature") in feat_ids else default_feature,
            "category": it.get("kind"), "text": it.get("statement") or it.get("quote"),
            "source": it.get("source"), "evidence": it.get("quote"), "clarity": "clear",
            "proposed": "always", "owner": "verification_engineer", "blocking": False,
        })
    md = _markdown(tman, feats, reqs, str(spath), sha256_file(spath))
    md = md.replace("generated_by: formal-sva/fv_extract.py",
                    "generated_by: formal-sva/fv_analysis.py (do not edit; edit spec_analysis.json)")
    write_text(Path(tman["_paths"]["requirements"]), md)

    # Contract.
    properties = []
    creqs = []
    for it in items:
        sec = section_of(spec_lines, (_line_range(it.get("source")) or (1, 1))[0])
        evidence = {"section": sec, "quote": str(it.get("quote") or "")}
        mine = [p for p in it.get("properties") or [] if str(p.get("target") or it.get("target")) == t["id"]]
        ids = []
        for p in mine:
            q = {k: v for k, v in p.items() if k != "target"}
            q["req"] = engine_req_id(it["id"])
            q.setdefault("feature", it.get("feature") if it.get("feature") in feat_ids else default_feature)
            q.setdefault("evidence", evidence)
            q.setdefault("title", it.get("statement") or it["id"])
            properties.append(q)
            ids.append(q["id"])
        roles = {p.get("role") for p in mine}
        if roles == {"assume"}:
            disp = "assumption"
        elif it.get("verdict") == "partially_formalizable" or len(item_targets(it)) > 1:
            disp = "partially_formalized"
        else:
            disp = "formalized"
        creq = {"id": engine_req_id(it["id"]),
                "feature": it.get("feature") if it.get("feature") in feat_ids else default_feature,
                "disposition": disp, "reason": str(it.get("reason") or "")[:600],
                "evidence": evidence, "properties": ids}
        if disp == "partially_formalized":
            lim = "; ".join(str(m.get("info")) for m in it.get("missing") or []) or (
                "checked on target " + t["id"] + "; other parts are checked on "
                + ", ".join(x for x in item_targets(it) if x != t["id"]))
            creq["limitations"] = lim if len(lim) >= 20 else lim + " (see formalizability report)"
        creqs.append(creq)

    from fv_bundle import prepare
    from fv_contract import validate_design
    contract_path = Path(tman["_paths"]["contract"])
    out: dict[str, Any] = {"id": t["id"], "module": t["module"], "design": rel_to(project_root(manifest), tdesign),
                           "properties": len(properties), "requirements": len(creqs),
                           "errors": [], "warnings": []}
    try:
        bundle = prepare(tman, quiet=True)
    except FvError as exc:
        out["errors"].append(f"prepare: {exc}")
        return out
    iface_params = (bundle.get("interface") or {}).get("parameters") or {}
    params = dict(iface_params)
    params.update(t.get("parameters") or {})
    contract = {
        "schema_version": "1.0",
        "design": {"name": t["module"], "top": t["module"], "clock": t.get("clock"),
                   "reset": t.get("reset"), "parameters": params,
                   "notes": str(t.get("description") or "")[:300] or f"verification target {t['id']}"},
        "requirements": creqs,
        "properties": properties,
        "scope": {"configuration": params,
                  "reset_plan": t.get("reset_plan") or "free",
                  "proven": [f"Block-level properties of {t['module']} at the configuration above."],
                  "not_proven": list(t.get("not_proven") or []) or [
                      "Behaviour that depends on the surrounding design is not checked at this target."]},
    }
    for key in ("clocks", "resets"):
        if t.get(key):
            contract["design"][key] = t[key]
    if t.get("models"):
        contract["models"] = t["models"]
    write_json(contract_path, contract)
    try:
        validation, *_ = validate_design(tman, contract_path, False)
        out["errors"] += [str(e) for e in validation.errors]
        out["warnings"] += [str(w) for w in validation.warnings]
    except FvError as exc:
        out["errors"].append(f"validate: {exc}")
        return out
    if out["errors"]:
        return out
    try:
        from fv_render import render
        render(tman, contract_path, None, quiet=True)
        from fv_catalog import write_catalog
        write_catalog(tman, results=None)
    except FvError as exc:
        out["errors"].append(f"render: {exc}")
    return out


def _sva_blocks(checker_text: str) -> dict[str, str]:
    """Map property id -> its native SVA block (comment line + property)."""
    blocks: dict[str, str] = {}
    chunks = re.split(r"\n\s*\n", checker_text)
    for ch in chunks:
        m = re.search(r"^\s*//\s*((?:[A-Z][A-Za-z0-9]*-)[A-Za-z0-9_.-]+)\s+\[", ch, re.M)
        if m and re.search(r"\b(assert|assume|cover)\s+property\b", ch):
            blocks[m.group(1)] = ch.strip("\n")
    return blocks


# -- reports --------------------------------------------------------------------------------------

def _results_by_property(manifest: dict[str, Any], analysis: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for t in analysis.get("targets") or []:
        rpath = target_dir(manifest, t["id"]) / "formal" / "results" / "formal_results.json"
        if rpath.is_file():
            try:
                res = read_json(rpath)
            except FvError:
                continue
            for p in res.get("properties") or []:
                out[str(p.get("id"))] = {"status": p.get("status"), "target": t["id"],
                                         "activation": (p.get("activation") or {}).get("status"),
                                         "backend": (res.get("backend") or {}).get("name")}
    return out


def _item_status(item: dict[str, Any], results: dict[str, dict[str, Any]]) -> str:
    props = [p for p in item.get("properties") or [] if p.get("role") != "assume"]
    props += [{"id": r} for r in item.get("covered_by") or []]
    if not props or not results:
        return ""
    st = [str((results.get(str(p.get("id"))) or {}).get("status") or "NOT_RUN") for p in props]
    for bad in ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS"):
        if bad in st:
            return bad
    if "NOT_RUN" in st:
        return "NOT_RUN"
    if all(s in ("PROVEN", "COVERED") for s in st):
        return "PROVEN"
    return "BMC_PASS" if all(s in ("PROVEN", "BMC_PASS", "COVERED") for s in st) else ",".join(sorted(set(st)))


def build_reports(manifest: dict[str, Any], analysis: dict[str, Any], validation: Result,
                  extra: dict[str, Any], targets: list[dict[str, Any]]) -> dict[str, Any]:
    root = project_root(manifest)
    reports = Path(manifest["_paths"]["reports"])
    results = _results_by_property(manifest, analysis)
    items = analysis.get("items") or []
    feats = {f["id"]: f for f in _features(analysis)}
    by_feature: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        if it.get("kind") == "feature":
            continue
        by_feature[str(it.get("feature") or "(no feature)")].append(it)

    def feature_verdict(fid: str) -> str:
        own = next((x for x in items if x.get("id") == fid and x.get("kind") == "feature"), None)
        vs = [x.get("verdict") for x in by_feature.get(fid, [])]
        if own and own.get("verdict") in VERDICTS and not vs:
            return own["verdict"]
        if vs and all(v == "formalizable" for v in vs):
            return "formalizable"
        if vs and any(v in ("formalizable", "partially_formalizable") for v in vs):
            return "partially_formalizable"
        return "not_formalizable" if vs else (own or {}).get("verdict", "")

    rows = []
    for it in items:
        rows.append({
            "id": it.get("id"), "kind": it.get("kind"), "spec_ids": it.get("spec_ids") or [],
            "feature": it.get("feature"), "source": it.get("source"), "quote": it.get("quote"),
            "statement": it.get("statement"), "verdict": it.get("verdict"),
            "reason_class": it.get("reason_class"), "reason": it.get("reason"),
            "missing": it.get("missing") or [], "targets": item_targets(it),
            "properties": [p.get("id") for p in it.get("properties") or []],
            "covered_by": list(it.get("covered_by") or []),
            "findings": list(it.get("findings") or []),
            "status": _item_status(it, results),
        })
    counts = defaultdict(int)
    kind_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        counts[r["verdict"]] += 1
        kind_counts[r["kind"]][r["verdict"]] += 1
    missing_by_from: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        for m in it.get("missing") or []:
            missing_by_from[str(m.get("from"))].append({"item": it.get("id"), **m})
    fdoc = {
        "schema_version": "1.0",
        "generated_at": _now(),
        "design": analysis.get("design") or {},
        "summary": {"items": len(rows), "by_verdict": dict(counts),
                    "by_kind": {k: dict(v) for k, v in kind_counts.items()},
                    "properties": sum(len(r["properties"]) for r in rows),
                    "targets": len(analysis.get("targets") or []),
                    "unanalyzed_normative": len(extra.get("unanalyzed") or []),
                    "validation_errors": len(validation.errors)},
        "features": [{"id": fid, "text": (feats.get(fid) or {}).get("text"),
                      "verdict": feature_verdict(fid),
                      "items": [x.get("id") for x in by_feature.get(fid, [])]}
                     for fid in sorted(set(list(by_feature) + [f for f in feats]))],
        "items": rows,
        "missing_information": {k: v for k, v in missing_by_from.items()},
        "targets": [{**{k: t.get(k) for k in ("id", "module", "description", "parameters")},
                     "models": [m.get("name") for m in t.get("models") or []],
                     **next((x for x in targets if x["id"] == t["id"]), {})}
                    for t in analysis.get("targets") or []],
        "unanalyzed_normative": extra.get("unanalyzed") or [],
        "validation": {"errors": validation.errors, "warnings": validation.warnings},
        "failing_properties": sorted(
            [{"property": pid, **r} for pid, r in results.items()
             if r.get("status") in ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS")],
            key=lambda x: x["property"]),
    }
    write_json(reports / "formalizability.json", fdoc)
    write_text(reports / "formalizability.md", formalizability_markdown(fdoc))

    # SVA catalog --------------------------------------------------------------------------------
    cat_items = []
    for t in analysis.get("targets") or []:
        tdir = target_dir(manifest, t["id"])
        checker = tdir / "formal" / "src" / "generated" / "fv_sva_checker.sv"
        blocks = _sva_blocks(checker.read_text(encoding="utf-8")) if checker.is_file() else {}
        for it in items:
            for p in it.get("properties") or []:
                if str(p.get("target") or it.get("target")) != t["id"]:
                    continue
                pid = str(p.get("id"))
                r = results.get(pid) or {}
                cat_items.append({
                    "id": pid, "target": t["id"], "module": t["module"], "item": it.get("id"),
                    "spec_ids": it.get("spec_ids") or [], "feature": it.get("feature"),
                    "kind": p.get("kind"), "role": p.get("role"), "title": p.get("title"),
                    "fields": {k: p.get(k) for k in ("domain", "when", "trigger", "expr", "response",
                                                     "response_domain", "min_delay", "max_delay",
                                                     "signal", "cycles") if p.get(k) is not None},
                    "sva": blocks.get(pid, ""), "status": r.get("status"),
                    "activation": r.get("activation"), "source": it.get("source"),
                    "quote": it.get("quote"), "verdict": it.get("verdict"),
                })
    models = [{"target": t["id"], **m} for t in analysis.get("targets") or [] for m in t.get("models") or []]
    cdoc = {"schema_version": "1.0", "generated_at": _now(), "design": analysis.get("design") or {},
            "summary": {"properties": len(cat_items),
                        "by_role": {r: sum(1 for c in cat_items if c["role"] == r)
                                    for r in ("assert", "assume", "cover")},
                        "by_target": {t["id"]: sum(1 for c in cat_items if c["target"] == t["id"])
                                      for t in analysis.get("targets") or []},
                        "models": len(models)},
            "targets": [{k: t.get(k) for k in ("id", "module", "description", "parameters", "clock", "reset")}
                        for t in analysis.get("targets") or []],
            "models": models, "properties": cat_items}
    write_json(reports / "sva_catalog.json", cdoc)
    write_text(reports / "sva_catalog.md", catalog_markdown(cdoc))
    return {"formalizability_md": rel_to(root, reports / "formalizability.md"),
            "formalizability_json": rel_to(root, reports / "formalizability.json"),
            "sva_catalog_md": rel_to(root, reports / "sva_catalog.md"),
            "sva_catalog_json": rel_to(root, reports / "sva_catalog.json")}


def _md(s: Any) -> str:
    return str(s if s is not None else "").replace("|", "\\|").replace("\n", " ")


VERDICT_LABEL = {"formalizable": "FORMALIZABLE", "partially_formalizable": "PARTIAL",
                 "not_formalizable": "NOT FORMALIZABLE"}


def formalizability_markdown(doc: dict[str, Any]) -> str:
    s = doc["summary"]
    bv = s.get("by_verdict") or {}
    d = doc.get("design") or {}
    out = [
        f"# Formalizability report: {d.get('name') or d.get('top') or ''}",
        "",
        f"Spec: `{d.get('spec', '')}`",
        "",
        f"- **Spec points analyzed:** {s['items']}  ",
        f"  formalizable **{bv.get('formalizable', 0)}**, partial **{bv.get('partially_formalizable', 0)}**, "
        f"not formalizable **{bv.get('not_formalizable', 0)}**",
        f"- **SVA properties:** {s['properties']} on {s['targets']} verification target(s)",
        f"- **Normative statements not cited by any item:** {s['unanalyzed_normative']}",
        f"- **Validation errors:** {s['validation_errors']}",
        "",
        "Each spec point is classified with the reason. When information is missing, the table says "
        "what is needed, who must supply it (spec, RTL or engineer) and the recommendation.",
        "",
        "## Summary by kind",
        "",
        "| Kind | Formalizable | Partial | Not formalizable |",
        "|---|---:|---:|---:|",
    ]
    for k, v in sorted((s.get("by_kind") or {}).items()):
        out.append(f"| {k} | {v.get('formalizable', 0)} | {v.get('partially_formalizable', 0)} | "
                   f"{v.get('not_formalizable', 0)} |")
    out += ["", "## Features", "", "| Feature | Verdict | Spec points |", "|---|---|---|"]
    for f in doc.get("features") or []:
        out.append(f"| `{f['id']}` {_md(f.get('text'))[:80]} | **{VERDICT_LABEL.get(f['verdict'], f['verdict'])}** | "
                   f"{', '.join(f['items'])} |")
    out += ["", "## Verification targets", "",
            "| Target | Module | Properties | Models | Status | Why |", "|---|---|---:|---|---|---|"]
    for t in doc.get("targets") or []:
        status = "ERROR" if t.get("errors") else "OK"
        out.append(f"| `{t['id']}` | `{t.get('module')}` | {t.get('properties', 0)} | "
                   f"{', '.join(t.get('models') or []) or '-'} | {status} | {_md(t.get('description'))[:120]} |")
    runs = [t for t in doc.get("targets") or [] if t.get("run")]
    if runs:
        out += ["", "## Pre-review formal run (preview, not signoff)", "",
                "The SVA were run before human approval so the reviewer sees which hold. These results are "
                "never signoff evidence; signoff needs `approve-sva` and the ordered run.", "",
                "| Target | Backend | Overall | Statuses |", "|---|---|---|---|"]
        for t in runs:
            r = t["run"]
            st = ", ".join(f"{k} {v}" for k, v in sorted((r.get("statuses") or {}).items()))
            out.append(f"| `{t['id']}` | {r.get('backend')} | **{r.get('overall')}** | {st} |")
    found = [(r, f) for r in doc.get("items") or [] for f in r.get("findings") or []]
    failing = doc.get("failing_properties") or []
    if found or failing:
        out += ["", "## Findings", "",
                "Each failing property is a candidate RTL bug, spec gap or wrong property. The analysis "
                "explains it and names the owner; formal-sva does not change the RTL or the spec.", "",
                "| Spec point | Property | Result | Owner | Finding |", "|---|---|---|---|---|"]
        explained = set()
        for r, f in found:
            pid = f.get("property") or ""
            explained.add(pid)
            st = next((x.get("status") for x in failing if x["property"] == pid), "")
            out.append(f"| `{r['id']}` | {pid or '-'} | {st or '-'} | **{f.get('owner')}** | {_md(f.get('finding'))} |")
        for x in failing:
            if x["property"] not in explained:
                out.append(f"| - | {x['property']} | {x.get('status')} | engineer | not yet triaged: read the "
                           "counterexample in the target's report |")
    by_feature: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in doc.get("items") or []:
        by_feature[str(r.get("feature") or "(no feature)") if r.get("kind") != "feature" else "(features)"].append(r)
    out += ["", "## Spec points", ""]
    for fid in sorted(by_feature):
        out += [f"### {fid}", "",
                "| ID | Kind | Source | Verdict | Reason | Missing information (from: recommendation) | SVA | Result |",
                "|---|---|---|---|---|---|---|---|"]
        for r in by_feature[fid]:
            miss = "<br>".join(f"**{_md(m.get('from'))}**: {_md(m.get('info'))} → {_md(m.get('recommendation'))}"
                               for m in r.get("missing") or []) or "-"
            out.append(
                f"| `{r['id']}` | {r['kind']} | {r.get('source') or ''} | "
                f"**{VERDICT_LABEL.get(r['verdict'], r['verdict'])}** | "
                f"*{_md(r.get('reason_class'))}*: {_md(r.get('reason'))} | {miss} | "
                f"{', '.join(r['properties']) or ('via ' + ', '.join(r['covered_by'][:6]) + ('…' if len(r['covered_by']) > 6 else '') if r.get('covered_by') else '-')} | "
                f"{r.get('status') or '-'} |")
        out.append("")
    mi = doc.get("missing_information") or {}
    if mi:
        out += ["## Missing information by owner", ""]
        for who in ("spec", "rtl", "engineer"):
            rows = mi.get(who) or []
            if not rows:
                continue
            out += [f"### From {who}", "", "| Spec point | Needed | Recommendation |", "|---|---|---|"]
            for m in rows:
                out.append(f"| `{m['item']}` | {_md(m.get('info'))} | {_md(m.get('recommendation'))} |")
            out.append("")
    un = doc.get("unanalyzed_normative") or []
    if un:
        out += ["## Normative statements not cited by any spec point", "",
                "These lines contain shall/must but no item cites them. Review whether they repeat an "
                "analyzed requirement or need their own item.", "", "| Line | Section | Text |", "|---:|---|---|"]
        for p in un:
            out.append(f"| {p['line']} | {_md(p['section'])[:40]} | {_md(p['text'])[:160]} |")
        out.append("")
    v = doc.get("validation") or {}
    if v.get("errors") or v.get("warnings"):
        out += ["## Validation", ""]
        out += [f"- ERROR `{e['code']}` {e['where']}: {_md(e['message'])}" for e in v.get("errors") or []]
        out += [f"- WARN `{w['code']}` {w['where']}: {_md(w['message'])}"
                for w in (v.get("warnings") or []) if w["code"] != "INVENTORY_NORMATIVE"]
        out.append("")
    for t in doc.get("targets") or []:
        if t.get("errors"):
            out += [f"### Target `{t['id']}` errors", ""] + [f"- {_md(e)}" for e in t["errors"]] + [""]
    return "\n".join(out)


def catalog_markdown(doc: dict[str, Any]) -> str:
    s = doc["summary"]
    d = doc.get("design") or {}
    out = [f"# SVA catalog: {d.get('name') or d.get('top') or ''}", "",
           f"- **Properties:** {s['properties']} (assert {s['by_role'].get('assert', 0)}, "
           f"assume {s['by_role'].get('assume', 0)}, cover {s['by_role'].get('cover', 0)})",
           f"- **Spec-model registers:** {s['models']}", "",
           "Every property traces to a spec point and its verbatim evidence. Properties are grouped "
           "by verification target (the module whose ports they use). Spec models are auxiliary "
           "registers that encode spec state the ports do not show (for example the committed PERIOD).",
           ""]
    for t in doc.get("targets") or []:
        props = [p for p in doc.get("properties") or [] if p["target"] == t["id"]]
        out += [f"## Target `{t['id']}`: `{t.get('module')}` ({len(props)} properties)", "",
                _md(t.get("description")), ""]
        models = [m for m in doc.get("models") or [] if m["target"] == t["id"]]
        if models:
            out += ["**Spec models**", "", "| Model | Width | Next state | Meaning |", "|---|---|---|---|"]
            for m in models:
                out.append(f"| `{m.get('name')}` | {m.get('width')} | `{_md(m.get('next'))}` | "
                           f"{_md(m.get('description'))} |")
            out.append("")
        out += ["| Property | Role | Kind | Spec point | Title | Result |", "|---|---|---|---|---|---|"]
        for p in props:
            out.append(f"| `{p['id']}` | {p['role']} | {p['kind']} | `{p['item']}` | "
                       f"{_md(p.get('title'))[:90]} | {p.get('status') or '-'} |")
        out.append("")
        for p in props:
            out += [f"### `{p['id']}` — {_md(p.get('title'))}", "",
                    f"- Spec point `{p['item']}` ({', '.join(p.get('spec_ids') or [])}), {p.get('source')}: "
                    f"\"{_md(p.get('quote'))[:300]}\""]
            if p.get("status"):
                out.append(f"- Result: **{p['status']}**"
                           + (f", activation {p['activation']}" if p.get("activation") else ""))
            out += ["", "```systemverilog", p.get("sva") or "// (not rendered: see target errors)", "```", ""]
    return "\n".join(out)


# -- top-level entry --------------------------------------------------------------------------------

def run_targets(manifest: dict[str, Any], analysis: dict[str, Any], targets_out: list[dict[str, Any]],
                backend: str | None = None, jobs: int | None = None, quiet: bool = False) -> None:
    """Pre-review run of every built target.

    Results are marked as a preview: the human SVA approval has not happened yet,
    so they are never signoff-ready (compute_signoff blocks on the bypass flag).
    A missing backend raises BackendUnavailable (exit 3, user decision).
    """
    import os
    from fv_run import run_all
    from fv_tools import BackendUnavailable  # noqa: F401  (propagates)
    prev = os.environ.get("FV_ALLOW_MISSING_SVA_APPROVAL")
    os.environ["FV_ALLOW_MISSING_SVA_APPROVAL"] = "1"
    try:
        for t in targets_out:
            if t.get("errors") or not t.get("properties"):
                continue
            tman = load_manifest(target_dir(manifest, t["id"]) / "formal" / "design.json")
            if not quiet:
                print(f"run: target {t['id']} ({t['module']})")
            try:
                results = run_all(tman, None, None, None, jobs, None, quiet=True, with_review=True)
            except FvError as exc:
                if str(exc).startswith("BACKEND_UNAVAILABLE") or type(exc).__name__ == "BackendUnavailable":
                    raise
                t.setdefault("errors", []).append(f"run: {exc}")
                continue
            t["run"] = {"overall": results["summary"]["overall"],
                        "statuses": results["summary"].get("statuses"),
                        "backend": (results.get("backend") or {}).get("name"),
                        "preview": True}
    finally:
        if prev is None:
            os.environ.pop("FV_ALLOW_MISSING_SVA_APPROVAL", None)
        else:
            os.environ["FV_ALLOW_MISSING_SVA_APPROVAL"] = prev


def analyze(manifest: dict[str, Any], quiet: bool = False, build: bool = True,
            run: bool = False, backend: str | None = None, jobs: int | None = None) -> dict[str, Any]:
    analysis = load(manifest)
    res, extra = validate(manifest, analysis)
    targets_out: list[dict[str, Any]] = []
    if build and res.ok:
        for t in analysis.get("targets") or []:
            if not any(t["id"] in item_targets(it) for it in analysis.get("items") or []):
                targets_out.append({"id": t["id"], "module": t["module"], "properties": 0,
                                    "errors": [], "warnings": ["no properties use this target"]})
                continue
            if not quiet:
                print(f"analyze: target {t['id']} ({t['module']})")
            targets_out.append(build_target(manifest, analysis, t, extra["spec_lines"], quiet=True))
    if run and res.ok:
        if backend:
            # A per-run backend choice is written into every target design.json.
            for t in targets_out:
                tdesign = target_dir(manifest, t["id"]) / "formal" / "design.json"
                if tdesign.is_file():
                    d = read_json(tdesign)
                    d.setdefault("formal", {})["backend"] = backend
                    write_json(tdesign, d)
        run_targets(manifest, analysis, targets_out, backend, jobs, quiet)
    artifacts = build_reports(manifest, analysis, res, extra, targets_out)
    target_errors = sum(len(t.get("errors") or []) for t in targets_out)
    summary = {
        "ok": res.ok and target_errors == 0,
        "errors": res.errors,
        "warnings": res.warnings,
        "targets": targets_out,
        "artifacts": artifacts,
    }
    write_json(Path(manifest["_paths"]["state"]).parent / "analysis.json",
               {"generated_at": _now(), **{k: v for k, v in summary.items() if k != "warnings"},
                "warnings": len(res.warnings)})
    return summary


# -- human approval and ordered run (analysis mode) -----------------------------------------------

def project_digest(manifest: dict[str, Any]) -> dict[str, Any]:
    """Digest over every target's SVA digest (contract + rendered SVA)."""
    import hashlib
    from fv_pipeline import sva_digest
    analysis = load(manifest)
    parts = {}
    for t in analysis.get("targets") or []:
        tdesign = target_dir(manifest, t["id"]) / "formal" / "design.json"
        if not tdesign.is_file():
            continue
        tman = load_manifest(tdesign)
        try:
            parts[t["id"]] = sva_digest(tman)["digest"]
        except FvError:
            continue
    blob = json.dumps(parts, sort_keys=True).encode("utf-8")
    return {"digest": hashlib.sha256(blob).hexdigest(), "targets": parts}


def approve(manifest: dict[str, Any], reviewer: str, via: str, note: str = "") -> Path:
    from fv_pipeline import sva_digest
    analysis = load(manifest)
    dig = project_digest(manifest)
    now = _now()
    for t in analysis.get("targets") or []:
        if t["id"] not in dig["targets"]:
            continue
        tman = load_manifest(target_dir(manifest, t["id"]) / "formal" / "design.json")
        d = sva_digest(tman)
        write_json(Path(tman["_paths"]["requirements"]).parent / "sva_approval.json", {
            "schema_version": "1.1", "approved": True, "reviewer": reviewer, "reviewed_at": now,
            "approved_via": via, "sva_digest": d["digest"], "contract_sha256": d["contract_sha256"],
            "manifest_sha256": d["manifest_sha256"], "project_digest": dig["digest"],
            "note": note or "approved from the project SVA catalog",
        })
    out = project_root(manifest) / "formal" / "spec" / "sva_approval.json"
    write_json(out, {"schema_version": "1.1", "approved": True, "reviewer": reviewer,
                     "reviewed_at": now, "approved_via": via, "project_digest": dig["digest"],
                     "targets": dig["targets"], "note": note})
    return out


def run_all_targets(manifest: dict[str, Any], backend: str | None = None, jobs: int | None = None,
                    quiet: bool = False) -> dict[str, Any]:
    """Ordered run after human approval: build, check approval, run every target, report."""
    from fv_pipeline import check_sva_approval
    from fv_run import run_all
    doc = analyze(manifest, quiet=quiet, build=True)
    if not doc["ok"]:
        return {"overall": "FAIL", "stage": "analyze", **doc}
    analysis = load(manifest)
    targets = doc["targets"]
    for t in targets:
        if t.get("errors") or not t.get("properties"):
            continue
        tman = load_manifest(target_dir(manifest, t["id"]) / "formal" / "design.json")
        if backend:
            d = read_json(Path(tman["_path"]))
            d.setdefault("formal", {})["backend"] = backend
            write_json(Path(tman["_path"]), d)
            tman = load_manifest(Path(tman["_path"]))
        check_sva_approval(tman, strict=True)
        if not quiet:
            print(f"run: target {t['id']} ({t['module']})")
        results = run_all(tman, None, None, None, jobs, None, quiet=True, with_review=True)
        t["run"] = {"overall": results["summary"]["overall"], "statuses": results["summary"].get("statuses"),
                    "backend": (results.get("backend") or {}).get("name"), "preview": False,
                    "signoff_ready": (results.get("signoff") or {}).get("signoff_ready")}
    res, extra = validate(manifest, analysis)
    artifacts = build_reports(manifest, analysis, res, extra, targets)
    overall = "PASS" if all((t.get("run") or {}).get("overall") == "PASS"
                            for t in targets if t.get("properties")) else "FAIL"
    return {"overall": overall, "targets": targets, "artifacts": artifacts}
