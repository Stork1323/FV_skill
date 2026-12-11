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
    SKILL_ROOT,
    FvError,
    artifact_mode,
    is_concise,
    load_manifest,
    normalize_text,
    words,
    output_root,
    project_root,
    read_json,
    rel_to,
    resolve_path,
    sha256_file,
    write_json,
    write_text,
)
from fv_context import CONTEXT_KEYS, is_context_target

ANALYSIS_SCHEMA_VERSION = "2.0"
SKILL_PROMPT = SKILL_ROOT / "prompts" / "analyze.md"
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
    id_re = re.compile(rf"\b((?:{pref})-[A-Z0-9-]*\d+[A-Z]?)\b")
    multi_re = re.compile(rf"^\|\s*([^|]*\b(?:{pref})-[A-Z0-9-]*\d+[A-Z]?\b[^|]*)\|")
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
        mm = None if m else multi_re.match(s)
        ids_in_cell = id_re.findall(mm.group(1)) if mm else []
        if mm and len(ids_in_cell) > 1 and len(re.sub(r"[`*\s/,;&]|and", "", mm.group(1))) <= \
                sum(len(x) for x in ids_in_cell):
            # "| SVA-001 / COV-001 | ..." : a first cell that lists only IDs.
            cells = [c.strip() for c in s.strip().strip("|").split("|")]
            text = cells[1] if len(cells) > 1 else s.strip()
            for pid in ids_in_cell:
                if pid in seen:
                    continue
                seen.add(pid)
                prefix = pid.split("-")[0]
                kind = {"FEAT": "feature", "SVA": "assertion", "ASSERT": "assertion",
                        "PROP": "assertion", "COV": "coverage", "INV": "invariant"}.get(prefix, "requirement")
                points.append({"id": pid, "class": "defined", "kind": kind, "line": i,
                               "section": section_of(lines, i), "text": text[:400]})
            continue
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

def _quote_of(lines: list[str], point: dict[str, Any]) -> str:
    """The inventory text of a point, as a verbatim excerpt of its line."""
    text = str(point.get("text") or "").strip()
    line = lines[point["line"] - 1] if 0 < point["line"] <= len(lines) else ""
    if text and _norm(text) in _norm(line) and _quote_ok(text):
        return text[:300]
    # A short inventory text (a feature-table name such as "AXI ID echo") is not a sentence
    # the contract accepts as evidence; quote the whole line (the table row) instead.
    return line.strip().strip("|").strip()[:300]


QUOTE_MIN_CHARS = 20
QUOTE_MIN_WORDS = 3


def _quote_ok(quote: str) -> bool:
    """Same evidence rule as the contract validator (fv_contract EVIDENCE_QUOTE)."""
    quote = quote.strip()
    return len(quote) >= QUOTE_MIN_CHARS and len(words(quote)) >= QUOTE_MIN_WORDS


def _declared_in_sources(manifest: dict[str, Any], module: str) -> bool:
    """True when some RTL source of the design declares ``module``."""
    try:
        from fv_common import source_files
        paths = source_files(manifest)["sources"]
    except Exception:  # noqa: BLE001 - only used for a hint
        return False
    pat = re.compile(r"\bmodule\s+(?:automatic\s+|static\s+)?" + re.escape(module) + r"\b")
    for p in paths:
        try:
            if pat.search(Path(p).read_text(encoding="utf-8", errors="replace")):
                return True
        except OSError:
            continue
    return False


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


def _inventory_ports(manifest: dict[str, Any]) -> dict[str, dict[str, dict[str, Any]]]:
    """module -> port name -> port, from the cached RTL inventory (empty if there is none)."""
    try:
        doc = read_json(output_root(manifest) / "formal" / "spec" / "rtl_modules.json")
    except Exception:
        return {}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for m in (doc.get("modules") if isinstance(doc, dict) else None) or []:
        if isinstance(m, dict) and m.get("module"):
            out[str(m["module"])] = {str(q.get("name")): q for q in m.get("ports") or []
                                     if isinstance(q, dict) and q.get("name")}
    return out


def _target_signal(t: dict[str, Any], key: str) -> str | None:
    v = t.get(key)
    if isinstance(v, dict):
        return str(v.get("signal") or "") or None
    return str(v) if v else None


OVERLAP_BUDGET_S = 30.0    # per target: duplicate and implied-property checks together


def _check_overlaps(manifest: dict[str, Any], tids: dict[str, dict[str, Any]],
                    checks: list[tuple[str, str, dict[str, Any], str]], res: Result) -> None:
    """One behaviour, one property: properties of one target that check the same thing.

    Same claim (same role, clock, reset handling, timing and logically equivalent
    conditions) is an error: the SVA would be generated, run and reviewed twice. An
    `always` property implied by another one is a warning: it only adds a failure of its
    own. The fix is `covered_by`, which lets several spec points cite one property.
    """
    import time
    from fv_equiv import CompareBudget, claim, duplicates

    ports_by_module = _inventory_ports(manifest)
    where = {id(p): (w, iid) for w, iid, p, _t in checks}
    for tid, t in tids.items():
        props = [p for _w, _i, p, tt in checks if tt == tid]
        if len(props) < 2:
            continue
        ports: dict[str, dict[str, Any]] = {}
        if not t.get("parameters"):         # inventory widths are at the default parameters
            ports.update(ports_by_module.get(str(t.get("module"))) or {})
            ctx_mod = (t.get("context") or {}).get("module") if isinstance(t.get("context"), dict) else None
            for name, q in (ports_by_module.get(str(ctx_mod)) or {}).items() if ctx_mod else ():
                ports.setdefault(name, q)
        clk, rst = _target_signal(t, "clock"), _target_signal(t, "reset")
        deadline = time.monotonic() + OVERLAP_BUDGET_S

        def skipped(stage: str) -> None:
            res.warn("PROPERTY_OVERLAP_SKIPPED", f"targets.{tid}",
                     f"the {stage} check of target {tid!r} was stopped after {OVERLAP_BUDGET_S:g} s "
                     f"({len(props)} properties); duplicate or implied properties on this target "
                     "may be unreported. Review them by hand, or split very large conditions")
        try:
            dups = duplicates(props, ports, clk, rst, deadline=deadline)
        except CompareBudget:
            skipped("duplicate-property")
            continue
        except Exception:    # never let the comparison hide the other validation results
            continue
        dup_ids = set()
        for dup, first in dups:
            w, iid = where[id(dup)]
            _fw, fiid = where[id(first)]
            dup_ids.add(id(dup))
            if iid == fiid:
                res.error("PROPERTY_DUPLICATE", w,
                          f"{dup.get('id')} checks the same as {first.get('id')} on target {tid!r}; "
                          f"delete {dup.get('id')}")
            else:
                res.error("PROPERTY_DUPLICATE", w,
                          f"{dup.get('id')} checks the same as {first.get('id')} (item {fiid}) on target "
                          f"{tid!r}: write the check once. Delete {dup.get('id')} and add "
                          f"\"{first.get('id')}\" to `covered_by` of {iid} (or keep {dup.get('id')} and "
                          f"cite it from {fiid} instead)")
        alw = []
        for p in props:
            if id(p) in dup_ids or p.get("kind") != "always" or p.get("role") not in ("assert", "assume"):
                continue
            c = claim(p, ports, clk, rst)
            if c is not None and c.conditions and c.conditions[0].formula is not None:
                alw.append((p, c))
        out_of_time = False
        for i, (p, c) in enumerate(alw):
            if out_of_time:
                break
            for q, d in alw[i + 1:]:
                if c.key != d.key:
                    continue
                if time.monotonic() > deadline:
                    skipped("implied-property")
                    out_of_time = True
                    break
                if c.conditions[0].implies(d.conditions[0]):
                    strong, weak = p, q
                elif d.conditions[0].implies(c.conditions[0]):
                    strong, weak = q, p
                else:
                    continue
                w, iid = where[id(weak)]
                _sw, siid = where[id(strong)]
                res.warn("PROPERTY_IMPLIED", w,
                         f"{weak.get('id')} is implied by {strong.get('id')} (item {siid}) on target "
                         f"{tid!r}: whenever {strong.get('id')} holds, {weak.get('id')} holds too. Keep it "
                         f"only if {iid} needs a failure of its own; otherwise delete it and add "
                         f"\"{strong.get('id')}\" to `covered_by` of {iid}")


def validate(manifest: dict[str, Any], analysis: dict[str, Any] | None = None) -> tuple[Result, dict[str, Any]]:
    res = Result()
    analysis = analysis if analysis is not None else load(manifest)
    spath = spec_path(manifest)
    spec_text = spath.read_text(encoding="utf-8")
    lines = spec_text.splitlines()
    prefixes = tuple((analysis.get("inventory") or {}).get("id_prefixes") or DEFAULT_ID_PREFIXES)
    defined = {p["id"]: p for p in inventory(spec_text, prefixes) if p["class"] == "defined"}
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
        ctx = t.get("context")
        if ctx is not None and not isinstance(ctx, dict):
            res.error("TARGET_CONTEXT", where, "`context` must be an object: {\"module\": parent module "
                      "(optional), \"instance\": instance path under the design top (optional)}")
        elif isinstance(ctx, dict):
            bad = sorted(set(ctx) - CONTEXT_KEYS)
            if bad:
                res.error("TARGET_CONTEXT", where, f"unknown context key(s) {', '.join(bad)}; allowed: "
                          + ", ".join(sorted(CONTEXT_KEYS)))
        if is_context_target(t):
            if t.get("parameters"):
                res.error("TARGET_CONTEXT", where, "a target checked inside its parent takes its "
                          "configuration from the design top: remove `parameters` (set design.json "
                          "`parameters` instead)")
        elif not t.get("clock") or not t.get("reset"):
            res.error("TARGET", where, "target needs `clock` and `reset` (the module's own ports). A "
                      "module without its own clock or reset port (combinational logic, a storage "
                      "array) is checked inside its clocked parent: omit both, or add `context`")
        if not str(t.get("description") or "").strip():
            res.warn("TARGET", where, "describe why this module is a verification target")
        rd = t.get("required_depth")
        if rd is not None:
            if not isinstance(rd, int) or rd < 1:
                res.error("REQUIRED_DEPTH", where, "required_depth must be a positive integer (cycles)")
            elif not str(t.get("required_depth_reason") or "").strip():
                res.error("REQUIRED_DEPTH", where, "required_depth needs required_depth_reason: the spec "
                          "scenario it covers (e.g. 'fill the 8-entry FIFO and drain it: 8 + 8 + 2 latency')")
            elif t.get("depth") and int(t["depth"]) < int(rd):
                res.warn("REQUIRED_DEPTH", where, f"depth {t['depth']} is below required_depth {rd}: "
                         "bounded results cannot reach the scenario; raise depth")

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
            hint = ""
            if _declared_in_sources(manifest, str(t["module"])):
                hint = (": it is declared in the RTL sources but not instantiated under the top's "
                        "current parameters (e.g. a generate branch the default configuration "
                        "disables). Set the top parameters that enable it in design.json "
                        "`parameters`, then `fv.py analyze --refresh-inventory`")
            res.error("TARGET", f"target {tid}", f"module {t['module']!r} is not in the elaborated RTL "
                      f"under {manifest.get('top')}{hint}")

    # items ------------------------------------------------------------------------------------
    items = analysis.get("items") or []
    if not items:
        res.error("ITEMS", "items", "the analysis has no items")
    ids: set[str] = set()
    pids: set[str] = set()
    checks: list[tuple[str, str, dict[str, Any], str]] = []    # (where, item, property, target)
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
        # evidence: an ID-defined point's verbatim text is already in the inventory, so the
        # author may omit source/quote (or keep the scaffold's pre-filled ones).
        sids = [str(x) for x in it.get("spec_ids") or []]
        # Evidence is derived from the ID-defined points of the item; inventory ids
        # (NS-/INV- sentences) grouped with them need no evidence of their own.
        dsids = sorted((x for x in sids if x in defined), key=lambda x: defined[x]["line"])
        if dsids:
            if not it.get("source") or not str(it.get("quote") or "").strip() \
                    or str(it.get("quote") or "").startswith("TODO"):
                # Quote the lowest-line point: the contract takes the evidence section from
                # the first line of `source`, so the quote must come from that section.
                first = defined[dsids[0]]
                lo = first["line"]
                hi = max(defined[x]["line"] for x in dsids)
                it["source"] = f"L{lo}" if lo == hi else f"L{lo}-L{hi}"
                it["quote"] = _quote_of(lines, first)
                it["_evidence"] = "inventory"
            covered_lines.update(defined[x]["line"] for x in dsids)
        rng = _line_range(it.get("source"))
        quote = str(it.get("quote") or "")
        if not rng:
            res.error("SOURCE", where, "source must be L<n> or L<n>-L<m> in the specification")
        elif rng[1] > len(lines):
            res.error("SOURCE", where, f"source {it.get('source')} is beyond the end of the spec")
        else:
            covered_lines.update(range(rng[0], rng[1] + 1))
            window = _norm("\n".join(lines[rng[0] - 1:rng[1]]))   # per line: `_` pairs never span lines
            if not _quote_ok(quote):
                res.error("QUOTE", where, "quote must be a verbatim sentence or clause "
                          f"(>= {QUOTE_MIN_CHARS} characters, >= {QUOTE_MIN_WORDS} words); "
                          "quote the whole sentence or table row")
            elif _norm(quote) not in window:
                res.error("QUOTE", where, f"quote is not verbatim inside {it.get('source')}")
        # properties
        props = it.get("properties") or []
        covered_by = it.get("covered_by") or []
        if verdict in ("formalizable", "partially_formalizable") and not props and not covered_by:
            res.error("PROPERTIES", where, f"a {verdict} item needs properties, or `covered_by` "
                      "naming the properties of other items that check it")
        if verdict == "not_formalizable" and props:
            res.error("PROPERTIES", where, "a not_formalizable item must not carry properties")
        elif verdict == "not_formalizable" and covered_by:
            res.error("PROPERTIES", where, "a not_formalizable item must not list `covered_by`; if "
                      "the named properties check this spec point, classify it formalizable (or "
                      "partially_formalizable) and keep `covered_by`, otherwise drop `covered_by`")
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
            else:
                checks.append((pw, iid, p, tgt))
            if p.get("req") and p.get("req") != iid:
                res.error("PROPERTY", pw, "property `req` is filled automatically; omit it")

    for i, it in enumerate(items):
        for ref in (it.get("covered_by") or []) if isinstance(it, dict) else []:
            if str(ref) not in pids:
                res.error("COVERED_BY", f"items[{i}] ({it.get('id')})",
                          f"covered_by names unknown property {ref!r}")
    _check_overlaps(manifest, tids, checks, res)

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


def write_inventory(manifest: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(Re)write the generated inventory: spec_points.md and rtl_modules.json.

    Never touches spec_analysis.json, so it is safe after the RTL view changed
    (defines, cell models) or the spec was updated.
    """
    spath = spec_path(manifest)
    text = spath.read_text(encoding="utf-8")
    inv = inventory(text)
    modules = rtl_modules(manifest)   # an unreadable RTL is an error, not an empty list
    write_json(output_root(manifest) / "formal" / "spec" / "rtl_modules.json",
               {"schema_version": "1.0", "modules": modules})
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
    return inv, modules


def _clean(d: Any) -> Any:
    return {k: v for k, v in d.items() if k != "inferred"} if isinstance(d, dict) else d


def _scaffold_top_target(manifest: dict[str, Any]) -> dict[str, Any]:
    t = {"id": "top", "module": manifest.get("top"),
         "clock": _clean(manifest.get("clock")), "reset": _clean(manifest.get("reset")),
         "parameters": manifest.get("parameters") or {}, "models": [],
         "description": "Top-level integration properties (ports of the IP)."}
    if manifest.get("clocks"):
        # Multi-domain: the target must declare every clock and reset, or the other
        # domains' resets become free inputs and properties fail spuriously.
        t["clocks"] = [_clean(c) for c in manifest["clocks"]]
        t["resets"] = [_clean(r) for r in manifest.get("resets") or []]
    return t


def scaffold(manifest: dict[str, Any], force: bool = False) -> Path:
    """Write a skeleton spec_analysis.json with every inventory point pre-listed."""
    path = analysis_path(manifest)
    if path.is_file() and not force:
        raise FvError(f"{path} exists; pass --force to overwrite the scaffold "
                      "(use `analyze --refresh-inventory` to only re-read the spec and RTL)")
    spath = spec_path(manifest)
    inv, _modules = write_inventory(manifest)
    lines = spath.read_text(encoding="utf-8").splitlines()
    items = []
    for p in inv:
        if p["class"] != "defined":
            continue
        items.append({
            "id": p["id"], "kind": p["kind"], "spec_ids": [p["id"]], "feature": "",
            "source": f"L{p['line']}", "quote": _quote_of(lines, p),
            "statement": p["text"], "verdict": "TODO", "reason": "TODO", "reason_class": "TODO",
            "missing": [], "target": "", "properties": [],
        })
    doc = {
        "schema_version": ANALYSIS_SCHEMA_VERSION,
        "design": {"name": manifest.get("name"), "top": manifest.get("top"),
                   "spec": rel_to(project_root(manifest), spath),
                   "spec_sha256": sha256_file(spath)},
        "targets": [_scaffold_top_target(manifest)],
        "items": items,
        "_inventory_note": (f"{len(items)} ID-defined points pre-listed; "
                            f"{sum(1 for p in inv if p['class'] != 'defined')} normative "
                            "statements/invariants are listed in formal/spec/spec_points.md. "
                            "Delete this key when done."),
    }
    write_json(path, doc)
    return path


# -- per-target engine projects -------------------------------------------------------------------

def target_dir(manifest: dict[str, Any], tid: str) -> Path:
    return output_root(manifest) / "formal" / "targets" / tid


def _abs(manifest: dict[str, Any], raw: Any) -> str:
    return str(resolve_path(project_root(manifest), raw))


def _target_manifest_doc(manifest: dict[str, Any], analysis: dict[str, Any],
                         t: dict[str, Any], ctx: dict[str, Any] | None = None) -> dict[str, Any]:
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
    formal["artifacts"] = artifact_mode(manifest)
    if t.get("depth"):
        formal["depth"] = int(t["depth"])
    doc = {
        "schema_version": "1.0",
        "name": f"{manifest.get('name') or manifest.get('top')}:{t['id']}",
        "top": t["module"],
        "spec": {"markdown": str(spec_path(manifest))},
        "rtl": rtl,
        "clock": _clean(t.get("clock")),
        "reset": _clean(t.get("reset")),
        "parameters": t.get("parameters") or {},
        "formal": formal,
        "generated_by": "formal-sva/fv_analysis.py",
    }
    if formal["artifacts"] == "concise":
        # One tools.json for the project; counterexamples and cover witnesses of every
        # target land in the project's reports/waveforms/.
        doc["paths"] = {"tools": manifest["_paths"]["tools"],
                        "waveforms": manifest["_paths"]["waveforms"]}
    for key in ("clocks", "resets"):
        if t.get(key):
            doc[key] = [_clean(x) for x in t[key]]
    if ctx:
        # Checked inside its clocked parent: the engine elaborates the generated harness,
        # whose inputs are the parent's inputs and whose outputs are the module's ports.
        doc["top"] = ctx["harness_module"]
        rtl["sources"] = list(rtl.get("sources") or []) + [ctx["harness_file"]]
        doc["rtl"] = rtl
        doc["clock"] = {"signal": ctx["clock"]["signal"], "edge": ctx["clock"]["edge"]}
        doc["reset"] = {k: ctx["reset"][k] for k in ("signal", "active", "kind", "cycles")}
        doc["parameters"] = dict(ctx.get("module_parameters") or {})
        for key in ("clocks", "resets"):
            if ctx.get(key):
                doc[key] = [dict(x) for x in ctx[key]]
        doc["context"] = {
            "module": ctx["module"], "instance": ctx["instance"],
            "context_module": ctx["context_module"], "relative_instance": ctx["relative_instance"],
            "clock_port": ctx["clock"]["port"], "reset_port": ctx["reset"]["port"],
            "inputs": [{"name": x["name"], "harness": x["harness"]} for x in ctx.get("inputs") or []],
            "ports": [{"name": q["name"], "direction": q["direction"]} for q in ctx.get("ports") or []
                      if q.get("observable")],
        }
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


def _slice_hash(t: dict[str, Any], items: list[dict[str, Any]]) -> str:
    import hashlib
    # Bound requirements and descriptions do not change the SVA: they must not stale results.
    meta = ("required_depth", "required_depth_reason", "description", "not_proven")
    t2 = {k: v for k, v in t.items() if k not in meta}
    items2 = [{**it, "properties": [{k: v for k, v in pr.items() if k != "required_depth"}
                                    for pr in it.get("properties") or []]} for it in items]
    blob = json.dumps({"target": t2, "items": items2}, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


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
    ctx = None
    if is_context_target(t):
        from fv_context import prepare as prepare_context, summary as context_summary
        try:
            ctx = prepare_context(manifest, t, tdir / "formal" / "context")
        except FvError as exc:
            return {"id": t["id"], "module": t["module"], "properties": 0,
                    "errors": [f"TARGET_CONTEXT: {exc}"], "warnings": []}
        try:
            mods = rtl_modules(manifest)
        except FvError:
            mods = []
        allowed = set((manifest.get("formal") or {}).get("allow_blackboxes") or [])
        bb = [b for b in undefined_modules(mods, ctx["context_module"]) if b not in allowed] if mods else []
        if bb:
            return {"id": t["id"], "module": t["module"], "properties": 0, "warnings": [],
                    "errors": [f"BLACKBOX: the context module {ctx['context_module']} instantiates "
                               f"modules with no RTL ({', '.join(bb)})"]}
    write_json(tdesign, _target_manifest_doc(manifest, analysis, t, ctx))
    tools_src = Path(manifest["_paths"]["tools"])
    if tools_src.is_file() and not is_concise(manifest):
        (tdir / "formal" / "tools.json").write_text(tools_src.read_text(encoding="utf-8"), encoding="utf-8")
    tman = load_manifest(tdesign)

    feats = _features(analysis)
    feat_ids = {f["id"] for f in feats}
    # Items without a feature go to an explicit bucket; never borrow a real feature
    # (that made per-target and project feature verdicts contradict each other).
    if any(not it.get("feature") or it.get("feature") not in feat_ids
           for it in analysis.get("items") or [] if t["id"] in item_targets(it)):
        feats = feats + [{"id": "F-UNASSIGNED", "class": "Optional",
                          "text": "spec points with no feature in the analysis", "source": ""}]
        feat_ids = {f["id"] for f in feats}
    default_feature = "F-UNASSIGNED" if "F-UNASSIGNED" in feat_ids else feats[0]["id"]
    items = [it for it in analysis.get("items") or []
             if t["id"] in item_targets(it) and it.get("verdict") != "not_formalizable"]
    # A target judges only the features it checks; features of other targets are judged
    # once, over all targets, in the project report (otherwise every target lists every
    # other feature as NOT_CHECKED and blocks signoff for nothing).
    used = {it.get("feature") if it.get("feature") in feat_ids else default_feature for it in items}
    if used:
        feats = [f for f in feats if f["id"] in used]
        feat_ids = {f["id"] for f in feats}
    spath = spec_path(manifest)
    reqs = []
    for it in items:
        reqs.append({
            "id": engine_req_id(it["id"]), "title": (it.get("title") or it.get("statement") or it["id"])[:80],
            "feature": it.get("feature") if it.get("feature") in feat_ids else default_feature,
            "category": ("coverage" if {p.get("role") for p in it.get("properties") or []
                                        if str(p.get("target") or it.get("target")) == t["id"]} == {"cover"}
                         else it.get("kind")),
            "text": it.get("statement") or it.get("quote"),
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
            q = {k: v for k, v in p.items() if k not in ("target", "required_depth")}
            q["req"] = engine_req_id(it["id"])
            if ctx and ctx.get("clocks") and not q.get("clock") and not q.get("domain"):
                q["clock"] = ctx["clock"]["signal"]     # the parent's corresponding clock
            q.setdefault("feature", it.get("feature") if it.get("feature") in feat_ids else default_feature)
            q.setdefault("evidence", evidence)
            q.setdefault("title", it.get("statement") or it["id"])
            properties.append(q)
            ids.append(q["id"])
        roles = {p.get("role") for p in mine}
        # Each target checks its own slice of the item. Being checked on two targets is not
        # "partial": only the analysis verdict says that. A slice that only has covers is a
        # reachability obligation on this target (requirement category "coverage").
        if roles == {"assume"}:
            disp = "assumption"
        elif roles == {"cover"}:
            disp = "formalized"     # this slice is a reachability obligation; partiality is
                                    # reported once, at item level, by the analysis
        elif it.get("verdict") == "partially_formalizable":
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
    if ctx:
        out["context"] = context_summary(ctx)
        for u in ctx.get("unobservable") or []:
            out["warnings"].append(f"TARGET_CONTEXT: port {u['port']} of {t['module']} cannot be "
                                   f"observed in {ctx['context_module']} ({u['why']})")
        out["warnings"] += [f"TARGET_CONTEXT: {n}" for n in ctx.get("notes") or []]
    try:
        bundle = prepare(tman, quiet=True)
    except FvError as exc:
        out["errors"].append(f"prepare: {exc}")
        return out
    iface_params = (bundle.get("interface") or {}).get("parameters") or {}
    params = dict(iface_params)
    params.update(t.get("parameters") or {} if not ctx else ctx.get("module_parameters") or {})
    apath = analysis_path(manifest)
    contract = {
        "schema_version": "1.0",
        "provenance": {
            "model": str((analysis.get("provenance") or {}).get("model")
                         or "LLM author of formal/spec/spec_analysis.json"),
            "prompt_versions": {"analyze.md": sha256_file(SKILL_PROMPT) if SKILL_PROMPT.is_file() else ""},
            # Hash of this target's own slice of the analysis, so editing an item of
            # another target does not make this target's results stale.
            "input_hashes": {"target_analysis_sha256": _slice_hash(t, items),
                             "spec_sha256": sha256_file(spath)},
            "validation_feedback": [], "repair_history": [],
            "generated_by": "formal-sva/fv_analysis.py (target " + t["id"] + ")",
        },
        "design": {"name": tman.get("name") or t["module"], "top": tman["top"],
                   "clock": _clean(tman.get("clock")), "reset": _clean(tman.get("reset")), "parameters": params,
                   "notes": str(t.get("description") or "")[:300] or f"verification target {t['id']}"},
        "requirements": creqs,
        "properties": properties,
        "scope": {"configuration": params,
                  "reset_plan": t.get("reset_plan") or "free",
                  "proven": [f"Block-level properties of {t['module']} at the configuration above."
                             if not ctx else
                             f"Properties of {t['module']} (instance {ctx['instance']}) inside "
                             f"{ctx['context_module']}, sampled on its clock {ctx['clock']['port']} "
                             f"({ctx['clock']['edge']}) under its reset {ctx['reset']['port']}."],
                  "not_proven": list(t.get("not_proven") or []) or (
                      ["Behaviour that depends on the surrounding design is not checked at this target."]
                      if not ctx else
                      [f"The inputs of {ctx['context_module']} are free: behaviour that depends on the "
                       f"design around {ctx['context_module']} is not checked at this target."])},
    }
    for key in ("clocks", "resets"):
        src = tman if ctx else t
        if src.get(key):
            contract["design"][key] = [_clean(x) for x in src[key]]
    if t.get("models"):
        contract["models"] = t["models"]
        if ctx and ctx.get("clocks"):
            contract["models"] = [m if m.get("clock") or m.get("domain")
                                  else {**m, "clock": ctx["clock"]["signal"]} for m in t["models"]]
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
        if not is_concise(tman):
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

def target_results(manifest: dict[str, Any], tid: str) -> tuple[dict[str, Any] | None, bool]:
    """(results, stale) of one target. Results of an older contract are stale: they
    describe other properties and must not be reported as the current status."""
    rpath = target_dir(manifest, tid) / "formal" / "results" / "formal_results.json"
    if not rpath.is_file():
        return None, False
    try:
        res = read_json(rpath)
    except FvError:
        return None, False
    cpath = target_dir(manifest, tid) / "formal" / "schemas" / "formal_contract.json"
    current = sha256_file(cpath) if cpath.is_file() else ""
    return res, bool(current) and (res.get("contract") or {}).get("sha256") != current


def _results_by_property(manifest: dict[str, Any], analysis: dict[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for t in analysis.get("targets") or []:
        res, stale = target_results(manifest, t["id"])
        if res is None or stale:
            continue
        for p in res.get("properties") or []:
            out[str(p.get("id"))] = {"status": p.get("status"), "target": t["id"],
                                     "activation": (p.get("activation") or {}).get("status"),
                                     "backend": (res.get("backend") or {}).get("name"),
                                     "depth": (p.get("config") or {}).get("depth") or p.get("depth")}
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
    # A target that was not run now keeps showing its last recorded run (if its
    # contract did not change since), so a plain `analyze` does not hide results.
    for t in targets:
        if t.get("run") or t.get("errors"):
            continue
        res, stale = target_results(manifest, t["id"])
        if res is None:
            continue
        if stale:
            t["run"] = {"overall": "STALE", "stale": True,
                        "note": "the SVA changed since this target last ran; re-run it (--run --target)"}
        else:
            t["run"] = {"overall": (res.get("summary") or {}).get("overall"),
                        "statuses": (res.get("summary") or {}).get("statuses"),
                        "backend": (res.get("backend") or {}).get("name"),
                        "preview": bool(res.get("sva_preview")), "from_previous_run": True}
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
        if own and own.get("verdict") in VERDICTS:
            return own["verdict"]   # the analysis' own judgement of the feature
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
        counts[str(r["verdict"])] += 1
        # An item that failed validation (no kind or verdict) still gets a row: the report is
        # written so the validation errors can be read next to it.
        kind_counts[str(r["kind"] or "(missing)")][str(r["verdict"])] += 1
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
    model_sv: dict[str, str] = {}
    cited: dict[str, list[str]] = defaultdict(list)     # property -> items citing it in covered_by
    for it in items:
        for ref in it.get("covered_by") or []:
            cited[str(ref)].append(str(it.get("id")))
    for t in analysis.get("targets") or []:
        tdir = target_dir(manifest, t["id"])
        checker = tdir / "formal" / "src" / "generated" / "fv_sva_checker.sv"
        ctext = checker.read_text(encoding="utf-8") if checker.is_file() else ""
        blocks = _sva_blocks(ctext)
        model_sv[t["id"]] = "\n\n".join(ch.strip("\n") for ch in re.split(r"\n\s*\n", ctext)
                                        if "// spec model" in ch)
        for it in items:
            for p in it.get("properties") or []:
                if str(p.get("target") or it.get("target")) != t["id"]:
                    continue
                pid = str(p.get("id"))
                r = results.get(pid) or {}
                cat_items.append({
                    "id": pid, "target": t["id"], "module": t["module"], "item": it.get("id"),
                    "spec_ids": it.get("spec_ids") or [], "also_items": cited.get(pid, []),
                    "feature": it.get("feature"),
                    "kind": p.get("kind"), "role": p.get("role"), "title": p.get("title"),
                    "fields": {k: p.get(k) for k in ("domain", "when", "trigger", "expr", "response",
                                                     "response_domain", "min_delay", "max_delay",
                                                     "signal", "cycles") if p.get(k) is not None},
                    "sva": blocks.get(pid, ""), "status": r.get("status"), "depth": r.get("depth"),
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
            "targets": [{**{k: t.get(k) for k in ("id", "module", "description", "parameters", "clock",
                                                   "reset", "depth")},
                         "context": next((x.get("context") for x in targets if x.get("id") == t["id"]), None),
                         "model_sv": model_sv.get(t["id"], "")}
                        for t in analysis.get("targets") or []],
            "models": models, "properties": cat_items}
    write_json(reports / "sva_catalog.json", cdoc)
    write_text(reports / "sva_catalog.md", catalog_markdown(cdoc))
    arts = {"formalizability_md": rel_to(root, reports / "formalizability.md"),
            "formalizability_json": rel_to(root, reports / "formalizability.json"),
            "sva_catalog_md": rel_to(root, reports / "sva_catalog.md"),
            "sva_catalog_json": rel_to(root, reports / "sva_catalog.json")}
    arts.update(write_project_views(manifest, analysis, fdoc, targets))
    return arts


# -- project-level views: summary, handoff, junit ------------------------------------------------

OPEN_STATUSES = ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS", "UNKNOWN", "NOT_REACHED_WITHIN_BOUND",
                 "VACUOUS", "BMC_PASS")
OWNER_GROUP = {"spec": "spec", "rtl": "rtl", "engineer": "verification", "verification": "verification"}


def _target_results(manifest: dict[str, Any], analysis: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Current (non-stale) results per target."""
    out: dict[str, dict[str, Any]] = {}
    for t in analysis.get("targets") or []:
        res, stale = target_results(manifest, t["id"])
        if res is not None and not stale:
            out[t["id"]] = res
    return out


def _main_log(p: dict[str, Any]) -> str:
    """The backend log that explains a property's status (proof phase first)."""
    for key in ("induction", "bmc", "rooted_check"):
        v = p.get(key)
        if isinstance(v, dict) and v.get("log") and (key != "induction" or v.get("result") != "pass"):
            return str(v["log"])
    return str(p.get("log") or "")


def _project_rel(manifest: dict[str, Any], tid: str, raw: Any) -> str:
    """A path recorded inside a target project, made relative to the main project."""
    if not raw:
        return ""
    p = Path(str(raw))
    if not p.is_absolute():
        p = target_dir(manifest, tid) / p
    return rel_to(project_root(manifest), p)


def write_project_views(manifest: dict[str, Any], analysis: dict[str, Any], fdoc: dict[str, Any],
                        targets: list[dict[str, Any]]) -> dict[str, str]:
    """summary.{md,json}, handoff.{md,json} and junit.xml for the whole project.

    The per-target engine projects keep only machine files; these are the single
    human-facing view of every target's results and open items.
    """
    root = project_root(manifest)
    reports = Path(manifest["_paths"]["reports"])
    tres = _target_results(manifest, analysis)
    refresh_cdc(manifest)
    run_by_target = {t["id"]: t.get("run") for t in targets if t.get("run")}
    approval = root / "formal" / "spec" / "sva_approval.json"
    preview = any((r or {}).get("preview") for r in run_by_target.values()) or any(
        d.get("sva_preview") for d in tres.values())
    approved = approval.is_file()
    if not tres:
        mode = "not run"
    elif preview:
        mode = "pre-review run (preview: SVA not approved yet, never signoff)"
    else:
        mode = "ordered run after SVA approval"

    # Properties ----------------------------------------------------------------------------
    props: list[dict[str, Any]] = []
    statuses: dict[str, int] = defaultdict(int)
    for tid, doc in tres.items():
        backend = (doc.get("backend") or {}).get("name")
        for p in doc.get("properties") or []:
            st = str(p.get("status") or "")
            statuses[st] += 1
            props.append({
                "id": p.get("id"), "target": tid, "role": p.get("role"), "kind": p.get("kind"),
                "auto": bool(p.get("auto")), "status": st, "backend": backend,
                "engine": (p.get("config") or {}).get("engine"),
                "depth": (p.get("config") or {}).get("depth") or p.get("depth"),
                "activation": (p.get("activation") or {}).get("status"),
                "triage": p.get("triage") or p.get("status_reason") or "",
                "error": str(p.get("error") or "")[:400] if st in ("ERROR", "TIMEOUT", "VACUOUS_PASS") else "",
                "cycle_table": p.get("cycle_table") if st == "FAIL" else None,
                "waveform": _project_rel(manifest, tid, p.get("waveform_vcd")),
                "log": "" if p.get("work_pruned") else _project_rel(manifest, tid, _main_log(p)),
            })
    attention = [p for p in props if p["status"] in OPEN_STATUSES]
    bound_assess(analysis, props)

    # Handoff: analysis gaps + findings + every target's open items ---------------------------
    hitems: list[dict[str, Any]] = []

    def add(group: str, kind: str, summary: str, *, item: str = "", prop: str = "", target: str = "",
            blocking: bool = False, recommendation: str = "") -> None:
        hitems.append({"id": f"H-{len(hitems) + 1:03d}", "group": group, "kind": kind,
                       "blocking": blocking, "item": item, "property": prop, "target": target,
                       "summary": summary, "recommendation": recommendation})

    for it in analysis.get("items") or []:
        for m in it.get("missing") or []:
            add(OWNER_GROUP.get(str(m.get("from")), "verification"), "missing_information",
                str(m.get("info") or ""), item=str(it.get("id")),
                blocking=it.get("verdict") != "formalizable",
                recommendation=str(m.get("recommendation") or ""))
        for f in it.get("findings") or []:
            add(OWNER_GROUP.get(str(f.get("owner")), "verification"), "finding",
                str(f.get("finding") or ""), item=str(it.get("id")), prop=str(f.get("property") or ""),
                blocking=True)
    explained = {h["property"] for h in hitems if h["property"]}
    for tid, doc in tres.items():
        hpath = target_dir(manifest, tid) / "formal" / "reports" / "handoff.json"
        if hpath.is_file():
            try:
                for h in (read_json(hpath).get("items") or []):
                    kind = str(h.get("kind") or "")
                    # A feature is judged over all targets and CDC once for the whole design
                    # (below); a target only sees its own share of both.
                    if kind.startswith(("feature_", "cdc_", "domain_declaration")):
                        continue
                    # A failure the analysis already explains (findings, with its owner) is
                    # not sent again as a generic RTL counterexample.
                    if str(h.get("property") or "") in explained and kind in (
                            "counterexample", "scenario_not_reached", "tool_error", "tool_timeout"):
                        continue
                    if any(x["kind"] == kind and x["property"] == str(h.get("property") or "")
                           and x["summary"] == str(h.get("summary") or "") for x in hitems):
                        continue
                    add(str(h.get("group") or "verification"), str(h.get("kind") or ""),
                        str(h.get("summary") or ""), item=str(h.get("requirement") or ""),
                        prop=str(h.get("property") or ""), target=tid, blocking=bool(h.get("blocking")))
            except FvError:
                pass
    for p in attention:
        if p["status"] in ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS") and p["id"] not in explained:
            if not any(h["property"] == p["id"] and h["kind"] not in ("bounded_only",) for h in hitems):
                add("verification", "untriaged_result", f"{p['id']} is {p['status']}: {p['triage']}",
                    prop=str(p["id"]), target=p["target"], blocking=True)
    feats_res = [{**f, "result": _feature_result(f, fdoc)} for f in fdoc.get("features") or []]
    rows_by_id = {r["id"]: r for r in fdoc.get("items") or []}
    for f in feats_res:
        if f.get("verdict") == "not_formalizable":
            continue
        if f["result"] in ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS", "NOT_RUN"):
            add("verification", "feature_" + f["result"].lower(),
                f"feature {f['id']} is {f['result']} (worst result over its spec points)",
                item=f["id"], blocking=True)
        elif f["result"] == "BOUNDED":
            add("verification", "feature_bounded", f"feature {f['id']} holds only within the bound "
                "(some properties are BMC_PASS)", item=f["id"])
        covers = [pid for i in f.get("items") or [] for pid in (rows_by_id.get(i) or {}).get("properties") or []
                  if str(pid).upper().startswith("COV")]
        if not covers and f["result"] != "-":
            add("verification", "feature_no_cover", f"feature {f['id']} has no explicit cover of its main "
                "scenario (auto activation covers only show that triggers are reachable)", item=f["id"])
    blocker = frontend_backend_blocker(manifest)
    if blocker:
        add("verification", "backend_rejects_rtl", blocker,
            recommendation="check the construct before the run; see formal/reports/cdc.md")
    cdc_path = reports / "cdc.json"
    if cdc_path.is_file():
        try:
            xs = read_json(cdc_path).get("crossings") or []
            for x in xs:
                if x.get("severity") == "error":
                    add("rtl", "cdc_" + str(x.get("class")),
                        f"{x.get('id')} {x.get('class')}: {', '.join(x.get('source') or [])} -> "
                        f"{x.get('destination')} ({x.get('to_domain')}), width {x.get('width')}",
                        recommendation="confirm the crossing is safe (quasi-static, handshake, gray code) "
                        "or fix the RTL; structural classification, not a proof")
            # Warnings are review items for the verification engineer, one per class.
            warn: dict[str, list[str]] = defaultdict(list)
            for x in xs:
                if x.get("severity") == "warning":
                    warn[str(x.get("class"))].append(str(x.get("id")))
            for cls, ids in sorted(warn.items()):
                hint = {"possible_sync_chain": "the RTL frontend abstracts these multi-bit registers; "
                        "confirm they are synchronizer cells (or set formal.cdc.sync_cells)",
                        "multi_bit_sync": "a multi-bit value is synchronized bit by bit: confirm it is "
                        "gray-coded or quasi-static",
                        "async_reset_crossing": "an asynchronous reset is generated in another domain: "
                        "confirm its release is synchronized"}.get(cls, "review the crossings in cdc.md")
                add("verification", "cdc_" + cls, f"{len(ids)} crossing(s) classed {cls}: "
                    + ", ".join(ids[:8]) + (" ..." if len(ids) > 8 else ""), recommendation=hint)
        except FvError:
            pass
    short = [p for p in props if (p.get("bound") or {}).get("verdict") in ("SHORT", "BELOW_FLOOR")]
    for p in short:
        b = p["bound"]
        add("verification", "bound_short",
            f"{p['id']} is BMC_PASS at {b['reached']} {b['unit']}, below the "
            + (f"required {b['required']}" if b["verdict"] == "SHORT" else f"floor {b['floor']}")
            + " for its scenario: the check never covered it",
            prop=str(p["id"]), target=p["target"], blocking=True,
            recommendation="raise the target depth / timeout, reduce the configuration, or add helper "
            "invariants for an unbounded proof")
    undecl = sorted({p["target"] for p in props if (p.get("bound") or {}).get("verdict") == "UNDECLARED"})
    for tid in undecl:
        add("verification", "required_depth_undeclared",
            f"target {tid} has bounded results but no required_depth: nobody has said how deep the "
            "spec scenarios are, so 'BMC_PASS at N' cannot be judged", target=tid,
            recommendation="declare targets[].required_depth with required_depth_reason in spec_analysis.json")
    by_group: dict[str, int] = defaultdict(int)
    for h in hitems:
        by_group[h["group"]] += 1
    hdoc = {"schema_version": "2.0", "generated_at": _now(), "design": analysis.get("design") or {},
            "rule": ("formal-sva reports these items and stops. It must not answer questions, guess "
                     "behaviour, weaken properties, or edit the spec/RTL to make checks pass."),
            "summary": {"items": len(hitems), "blocking": sum(1 for h in hitems if h["blocking"]),
                        "by_group": dict(by_group)},
            "items": hitems}
    write_json(reports / "handoff.json", hdoc)
    write_text(reports / "handoff.md", handoff_markdown(hdoc))

    # Signoff --------------------------------------------------------------------------------
    blocking: list[str] = []
    for tid, doc in tres.items():
        for r in ((doc.get("signoff") or {}).get("blocking_reasons") or []):
            blocking.append(f"{tid}: {r}")
    for t in targets:
        for e in t.get("errors") or []:
            blocking.append(f"{t['id']}: {e}")
    for p in short:
        blocking.append(f"{p['target']}: {p['id']} bound {p['bound']['reached']} below "
                        f"{p['bound']['required'] or p['bound']['floor']} {p['bound']['unit']}")
    signoff_ready = bool(tres) and not preview and approved and not blocking and all(
        (doc.get("signoff") or {}).get("signoff_ready") for doc in tres.values())

    feats = feats_res
    sdoc = {"schema_version": "1.0", "generated_at": _now(), "design": analysis.get("design") or {},
            "run": mode, "approved": approved, "signoff_ready": signoff_ready,
            "blocking_reasons": sorted(set(blocking)),
            "spec_points": fdoc["summary"], "features": feats,
            "targets": [{"id": t["id"], "module": t.get("module"), "properties": t.get("properties", 0),
                         "errors": t.get("errors") or [], **(t.get("run") or {}),
                         **({"context": t["context"]} if t.get("context") else {}),
                         "backend": ((tres.get(t["id"]) or {}).get("backend") or {}).get("name")
                         or (t.get("run") or {}).get("backend")}
                        for t in targets],
            "statuses": dict(statuses), "attention": attention,
            "handoff": hdoc["summary"],
            "waveforms": [p for p in props if p["waveform"]]}
    mpath = reports / "mutation.json"
    if mpath.is_file():
        try:
            mdoc = read_json(mpath)
            fresh = []
            for mt in mdoc.get("targets") or []:
                cpath = target_dir(manifest, mt.get("target", "")) / "formal" / "schemas" / "formal_contract.json"
                cur = sha256_file(cpath) if cpath.is_file() else ""
                mt["stale"] = bool(mt.get("contract_sha256")) and mt.get("contract_sha256") != cur
                fresh.append(mt)
            valid = [m for mt in fresh if not mt["stale"] for m in mt.get("mutants") or []
                     if m["status"] in ("KILLED", "SURVIVED")]
            killed = sum(1 for m in valid if m["status"] == "KILLED")
            sdoc["mutation"] = {"valid": len(valid), "killed": killed,
                                "kill_rate": round(100.0 * killed / len(valid), 1) if valid else None,
                                "stale_targets": [mt["target"] for mt in fresh if mt["stale"]]}
        except FvError:
            pass
    write_json(reports / "summary.json", sdoc)
    write_text(reports / "summary.md", summary_markdown(sdoc, has_cdc=(reports / "cdc.md").is_file()))

    arts = {"summary_md": rel_to(root, reports / "summary.md"),
            "handoff_md": rel_to(root, reports / "handoff.md")}
    if tres:
        from fv_run import _junit
        suites = "".join(_junit(doc) for doc in tres.values())
        write_text(reports / "junit.xml", f"<testsuites>\n{suites}</testsuites>\n")
        arts["junit"] = rel_to(root, reports / "junit.xml")
    return arts


PROPERTY_WINDOW = {"next": 1, "always": 0, "reset_value": 0, "cover": 0}


def _window(p: dict[str, Any]) -> int:
    """Cycles the obligation spans after its trigger."""
    kind = str(p.get("kind") or "")
    if kind == "response":
        return int(p.get("max_delay") or 1)
    if kind == "stability":
        return int(p.get("cycles") or 1)
    return PROPERTY_WINDOW.get(kind, 1)


def bound_assess(analysis: dict[str, Any], props: list[dict[str, Any]]) -> None:
    """Judge every bounded pass against the depth the spec scenario needs (O3).

    `required_depth` (cycles of the property's clock) comes from the analysis: per
    property, else per target. On a multi-clock target the backends count global
    steps (any clock edge), so the requirement is scaled by the number of clocks
    (an approximation for clocks of comparable frequency). Without a declaration
    the floor is the reset prefix + the property's own window + 1: a bound below it
    cannot have completed a single obligation.
    """
    targets = {t["id"]: t for t in analysis.get("targets") or []}
    spec_props: dict[str, dict[str, Any]] = {}
    for it in analysis.get("items") or []:
        for p in it.get("properties") or []:
            spec_props[str(p.get("id"))] = {**p, "target": p.get("target") or it.get("target")}
    for p in props:
        if p["status"] != "BMC_PASS":
            continue
        sp = spec_props.get(str(p["id"])) or {}
        t = targets.get(p["target"]) or {}
        n_clk = max(1, len(t.get("clocks") or []) or 1)
        cycles = int((t.get("reset") or {}).get("cycles") or 2)
        # Fastest schedule: every clock leaves reset, then the property's own clock ticks
        # through its window while the others may stay idle.
        floor = cycles * n_clk + _window(sp) + 1
        req = sp.get("required_depth") or t.get("required_depth")
        need = int(req) * n_clk if req else None
        reached = int(p.get("depth") or 0)
        p["bound"] = {"reached": reached, "required": need, "floor": floor,
                      "unit": "global steps" if n_clk > 1 else "cycles",
                      "source": ("property" if sp.get("required_depth") else "target") if req else None}
        if reached and reached < floor:
            p["bound"]["verdict"] = "BELOW_FLOOR"
        elif need is None:
            p["bound"]["verdict"] = "UNDECLARED"
        elif reached < need:
            p["bound"]["verdict"] = "SHORT"
        else:
            p["bound"]["verdict"] = "SUFFICIENT"


def _feature_result(f: dict[str, Any], fdoc: dict[str, Any]) -> str:
    rows = {r["id"]: r for r in fdoc.get("items") or []}
    ids = list(f.get("items") or []) + ([f["id"]] if f["id"] in rows else [])   # + its covered_by
    st = [rows[i].get("status") for i in ids if rows.get(i, {}).get("status")]
    for bad in ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS", "NOT_RUN"):
        if bad in st:
            return bad
    if not st:
        return "-"
    if all(s == "PROVEN" for s in st):
        return "PROVEN"
    return "BOUNDED" if all(s in ("PROVEN", "BMC_PASS") for s in st) else ",".join(sorted(set(st)))


def _mutation_line(m: dict[str, Any] | None) -> list[str]:
    if not m:
        return ["- **SVA strength (mutation):** not measured; run `fv.py mutate --design D`"]
    rate = "-" if m.get("kill_rate") is None else f"{m['kill_rate']}%"
    stale = f"; stale for {', '.join(m['stale_targets'])} (re-run mutate)" if m.get("stale_targets") else ""
    return [f"- **SVA strength (mutation):** {rate} of {m.get('valid', 0)} RTL bug mutants killed, "
            f"see [mutation.md](mutation.md){stale}"]


def summary_markdown(doc: dict[str, Any], has_cdc: bool = False) -> str:
    d = doc.get("design") or {}
    sp = doc.get("spec_points") or {}
    bv = sp.get("by_verdict") or {}
    st = doc.get("statuses") or {}
    out = [f"# Formal verification summary: {d.get('name') or d.get('top') or ''}", "",
           f"- **Run:** {doc.get('run')}",
           f"- **Signoff ready:** {'yes' if doc.get('signoff_ready') else 'no'}",
           f"- **Spec points:** {sp.get('items', 0)} (formalizable {bv.get('formalizable', 0)}, "
           f"partial {bv.get('partially_formalizable', 0)}, not formalizable {bv.get('not_formalizable', 0)})",
           f"- **Properties:** {sp.get('properties', 0)} on {sp.get('targets', 0)} target(s)"
           + (f"; results of {sum(st.values())} checks (incl. auto activation covers): "
              + ", ".join(f"{k} {v}" for k, v in sorted(st.items())) if st else ""),
           *(_mutation_line(doc.get("mutation"))),
           f"- **Open items for owners:** {(doc.get('handoff') or {}).get('items', 0)} "
           f"({(doc.get('handoff') or {}).get('blocking', 0)} blocking), see [handoff.md](handoff.md)",
           "",
           "`PROVEN` is an unbounded proof. `BMC_PASS` holds only up to the stated depth; the Depth column "
           "compares it with the spec scenario's `required_depth` (\"req. ?\" = not declared). "
           "A pre-review run is a preview: signoff needs `approve-sva` and `fv.py all`.", "",
           "## Features", "", "| Feature | Formalizable | Result | Spec points |", "|---|---|---|---|"]
    for f in doc.get("features") or []:
        text = "" if str(f.get("text") or "") == f["id"] else _md(f.get("text"))[:70]
        out.append(f"| `{f['id']}` {text} | {VERDICT_LABEL.get(f['verdict'], f['verdict'])} | "
                   f"**{f.get('result')}** | {len(f.get('items') or [])} |")
    out += ["", "## Targets", "", "Statuses count every check, including the auto activation covers (`ACT-*`).", "",
            "| Target | Module | Properties | Backend | Overall | Statuses | Regression |",
            "|---|---|---:|---|---|---|---|"]
    for t in doc.get("targets") or []:
        stt = ", ".join(f"{k} {v}" for k, v in sorted((t.get("statuses") or {}).items())) or "-"
        overall = "ERROR" if t.get("errors") else (t.get("overall") or "not run")
        reg = t.get("regression") or {}
        regs = reg.get("overall") or "-"
        if reg.get("update_refused"):
            regs += " (baseline not updated)"
        out.append(f"| `{t['id']}` | `{t.get('module')}`{_context_cell(t.get('context'))} | "
                   f"{t.get('properties', 0)} | {t.get('backend') or '-'} | **{overall}** | {stt} | {regs} |")
    att = doc.get("attention") or []
    if att:
        out += ["", "## Needs attention", "",
                "Everything that is not an unbounded proof or a reached cover, with the evidence to start triage.",
                "", "| Property | Target | Status | Depth | Triage | Evidence |", "|---|---|---|---:|---|---|"]
        order = {s: i for i, s in enumerate(OPEN_STATUSES)}
        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for p in att:
            # Identical tool errors (one unsupported construct breaks every property of a
            # target) are one row, with the error text the agent must act on.
            key = (p["target"], p["status"], p["error"]) if p["status"] == "ERROR" and p["error"] else \
                  (p["target"], p["status"], str(p["id"]))
            groups[key].append(p)
        for key in sorted(groups, key=lambda k: (order.get(k[1], 99), k[0], k[2])):
            ps = groups[key]
            p = ps[0]
            ids = ", ".join(f"`{x['id']}`" for x in ps[:6]) + (f" (+{len(ps) - 6})" if len(ps) > 6 else "")
            why = p["error"] or p["triage"]
            ev = " ".join(x for x in (f"[waveform]({_rel_from_reports(p['waveform'])})" if p["waveform"] else "",
                                       f"[log]({_rel_from_reports(p['log'])})" if p["log"] else "") if x) or "-"
            b = p.get("bound") or {}
            depth = str(p.get("depth") or "-")
            if b.get("verdict") in ("SHORT", "BELOW_FLOOR"):
                depth = f"**{b['reached']} < {b['required'] or b['floor']}**"
            elif b.get("verdict") == "SUFFICIENT":
                depth = f"{b['reached']} ≥ {b['required']}"
            elif b.get("verdict") == "UNDECLARED":
                depth = f"{b['reached']} (req. ?)"
            out.append(f"| {ids} | `{p['target']}` | **{p['status']}** | {depth} | "
                       f"{_md(why)[:300]} | {ev} |")
        fails = [p for p in att if p["status"] == "FAIL" and (p.get("cycle_table") or {}).get("rows")]
        if fails:
            out += ["", "## Counterexamples", "",
                    "Signals of interest sampled at each clock edge (last cycles of the trace; hex for buses). "
                    "Open the waveform for the full trace.", ""]
            for p in fails[:20]:
                ct = p["cycle_table"]
                out += [f"**`{p['id']}`** (`{p['target']}`, clock `{ct.get('clock') or '?'}`)", "",
                        "| Signal | " + " | ".join(str(c) for c in ct["cycles"]) + " |",
                        "|---|" + "---:|" * len(ct["cycles"])]
                for r in ct["rows"]:
                    out.append(f"| `{r['signal']}` | " + " | ".join(_md(v) for v in r["values"]) + " |")
                out.append("")
    blk = doc.get("blocking_reasons") or []
    if blk:
        out += ["", "## Why this is not signoff-ready", ""] + [f"- {_md(b)}" for b in blk[:30]]
        if len(blk) > 30:
            out.append(f"- ... {len(blk) - 30} more in summary.json")
    out += ["", "## Reports", "",
            "| File | Content |", "|---|---|",
            "| [formalizability.md](formalizability.md) | every spec point: formalizable or not, why, what is missing and from whom |",
            "| [sva_catalog.md](sva_catalog.md) | every SVA with its spec trace, native SystemVerilog and result |",
            "| [handoff.md](handoff.md) | open items routed to the spec, RTL and verification owners |"]
    if has_cdc:
        out.append("| [cdc.md](cdc.md) | clock/reset domains and clock-domain crossings |")
    if doc.get("mutation"):
        out.append("| [mutation.md](mutation.md) | SVA strength: bug mutants killed, survivors to review |")
    if doc.get("waveforms"):
        out.append(f"| [waveforms/](waveforms/) | {len(doc['waveforms'])} counterexample / cover-witness trace(s) (VCD + GTKWave) |")
    if doc.get("targets") and any(t.get("statuses") for t in doc["targets"]):
        out.append("| [junit.xml](junit.xml) | CI result, one test suite per target |")
    out.append("")
    return "\n".join(out)


def _rel_from_reports(path: str) -> str:
    """summary.md lives in formal/reports/: make a project-relative path clickable from there."""
    p = str(path)
    if p.startswith("formal/reports/"):
        return p[len("formal/reports/"):]
    if p.startswith("formal/"):
        return "../" + p[len("formal/"):]
    return p


def handoff_markdown(doc: dict[str, Any]) -> str:
    d = doc.get("design") or {}
    s = doc.get("summary") or {}
    out = [f"# Handoff: {d.get('name') or d.get('top') or ''}", "",
           f"{s.get('items', 0)} open item(s), {s.get('blocking', 0)} blocking. {doc.get('rule')}", ""]
    titles = {"spec": "Spec owner (spec author / spec-generation skill)",
              "rtl": "RTL owner (RTL designer / RTL-generation skill)",
              "verification": "Verification engineer"}
    for group in ("spec", "rtl", "verification"):
        rows = [h for h in doc.get("items") or [] if h["group"] == group]
        if not rows:
            continue
        out += [f"## {titles[group]} ({len(rows)})", "",
                "| ID | Blocking | Kind | Spec point / property | Item | Recommendation |",
                "|---|---|---|---|---|---|"]
        for h in rows:
            ref = " / ".join(x for x in (f"`{h['item']}`" if h["item"] else "",
                                         f"`{h['property']}`" if h["property"] else "") if x) or "-"
            out.append(f"| {h['id']} | {'yes' if h['blocking'] else 'no'} | {h['kind']} | {ref} | "
                       f"{_md(h['summary'])[:300]} | {_md(h.get('recommendation')) or '-'} |")
        out.append("")
    return "\n".join(out)


def _context_cell(ctx: dict[str, Any] | None) -> str:
    """Module column suffix for a target checked inside its clocked parent."""
    if not ctx or not ctx.get("module"):
        return ""
    return (f" in `{ctx['module']}` (`{ctx.get('instance')}`), clock `{ctx.get('clock')}`"
            + (f", reset `{ctx.get('reset')}`" if ctx.get("reset") else ""))


def _context_note(ctx: dict[str, Any]) -> str:
    text = (f"No clock of its own: checked inside `{ctx.get('module')}`, which instantiates it as "
            f"`{ctx.get('instance')}`, on clock `{ctx.get('clock')}` ({ctx.get('edge')}) and reset "
            f"`{ctx.get('reset')}` of `{ctx.get('module')}`")
    if ctx.get("why"):
        text += f" ({_md(ctx['why'])})"
    text += ". The portable SVA file binds the checker into that module."
    if ctx.get("unobservable"):
        text += " Not observable there: " + ", ".join(f"`{u}`" for u in ctx["unobservable"]) + "."
    return text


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
        text = "" if str(f.get("text") or "") == f["id"] else _md(f.get("text"))[:80]
        out.append(f"| `{f['id']}` {text} | **{VERDICT_LABEL.get(f['verdict'], f['verdict'])}** | "
                   f"{', '.join(f['items'])} |")
    out += ["", "## Verification targets", "",
            "| Target | Module | Properties | Models | Status | Why |", "|---|---|---:|---|---|---|"]
    for t in doc.get("targets") or []:
        status = "ERROR" if t.get("errors") else "OK"
        out.append(f"| `{t['id']}` | `{t.get('module')}`{_context_cell(t.get('context'))} | "
                   f"{t.get('properties', 0)} | {', '.join(t.get('models') or []) or '-'} | {status} | "
                   f"{_md(t.get('description'))[:120]} |")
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
                out.append(f"| - | {x['property']} | {x.get('status')} | engineer | not yet triaged: see summary.md (Needs attention) "
                           "for the waveform and log |")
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
    shown_warn = [w for w in (v.get("warnings") or []) if w["code"] != "INVENTORY_NORMATIVE"]
    if v.get("errors") or shown_warn:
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
        if t.get("context"):
            out += [_context_note(t["context"]), ""]
        models = [m for m in doc.get("models") or [] if m["target"] == t["id"]]
        if models:
            out += ["**Spec models**", "", "| Model | Width | Next state | Meaning |", "|---|---|---|---|"]
            for m in models:
                out.append(f"| `{m.get('name')}` | {m.get('width')} | `{_md(m.get('next'))}` | "
                           f"{_md(m.get('description'))} |")
            out.append("")
            if t.get("model_sv"):
                out += ["```systemverilog", t["model_sv"], "```", ""]
        out += ["| Property | Role | Kind | Spec point | Title | Result |", "|---|---|---|---|---|---|"]
        for p in props:
            also = "".join(f", `{x}`" for x in p.get("also_items") or [])
            out.append(f"| `{p['id']}` | {p['role']} | {p['kind']} | `{p['item']}`{also} | "
                       f"{_md(p.get('title'))[:90]} | {p.get('status') or '-'} |")
        out.append("")
        for p in props:
            ids = [x for x in (p.get("spec_ids") or []) if x != p["item"]]
            out += [f"### `{p['id']}` — {_md(p.get('title'))}", "",
                    f"- Spec point `{p['item']}`" + (f" ({', '.join(ids)})" if ids else "")
                    + f", {p.get('source')}: \"{_md(p.get('quote'))[:300]}\""]
            if p.get("also_items"):
                out.append("- Also checks " + ", ".join(f"`{x}`" for x in p["also_items"])
                           + " (they cite it in `covered_by`)")
            if p.get("status"):
                bound = (f" (depth {p['depth']})" if p.get("depth") and p["status"] in
                         ("BMC_PASS", "NOT_REACHED_WITHIN_BOUND") else "")
                out.append(f"- Result: **{p['status']}**{bound}"
                           + (f", activation {p['activation']}" if p.get("activation") else ""))
            out += ["", "```systemverilog", p.get("sva") or "// (not rendered: see target errors)", "```", ""]
    return "\n".join(out)


# -- top-level entry --------------------------------------------------------------------------------

def run_targets(manifest: dict[str, Any], analysis: dict[str, Any], targets_out: list[dict[str, Any]],
                backend: str | None = None, jobs: int | None = None, quiet: bool = False,
                properties: list[str] | None = None) -> None:
    """Pre-review run of the built targets.

    Results are marked as a preview: the human SVA approval has not happened yet,
    so they are never signoff-ready. A missing backend raises BackendUnavailable
    (exit 3, user decision). Targets run concurrently, sharing `jobs` workers, and
    one line is printed per finished property. With `properties`, only those (and
    their activation covers) run; the others keep their last results.
    """
    import os
    import sys
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor
    from fv_run import run_all
    from fv_tools import BackendUnavailable  # noqa: F401  (propagates)
    runnable = [t for t in targets_out if not t.get("errors") and t.get("properties")]
    if properties:
        wanted = {str(x) for x in properties}
        own: dict[str, list[str]] = {}
        for t in runnable:
            ids = {str(p.get("id")) for it in analysis.get("items") or []
                   for p in it.get("properties") or [] if str(p.get("target") or it.get("target")) == t["id"]}
            # Generated activation covers (ACT-*) are results of their own in the summary,
            # so they can be re-run by id too (from the last rendered harness).
            if any(x.upper().startswith("ACT-") for x in wanted):
                try:
                    from fv_yosys import load_harness
                    hman = load_manifest(target_dir(manifest, t["id"]) / "formal" / "design.json")
                    ids |= {str(p.get("id")) for p in load_harness(hman).get("properties") or []
                            if p.get("auto")}
                except (FvError, OSError):
                    pass
            if ids & wanted:
                own[t["id"]] = sorted(ids & wanted)
        unknown = wanted - {x for v in own.values() for x in v}
        if unknown:
            raise FvError("unknown property id(s): " + ", ".join(sorted(unknown)))
        runnable = [t for t in runnable if t["id"] in own]
    else:
        own = {}
    total_jobs = max(1, int(jobs or (manifest.get("formal") or {}).get("jobs") or 1))
    # Every target starts at once and takes tool slots from one shared pool of
    # `jobs`, so a long target uses the slots the short ones release.
    parallel = len(runnable) if total_jobs > 1 else 1
    per_target = total_jobs
    runnable.sort(key=lambda t: -int(t.get("properties") or 0))   # longest first
    lock = threading.Lock()
    started = time.time()

    def say(msg: str) -> None:
        if not quiet:
            with lock:
                print(msg, flush=True)

    def one(t: dict[str, Any]) -> None:
        tman = load_manifest(target_dir(manifest, t["id"]) / "formal" / "design.json")
        say(f"run: target {t['id']} ({t['module']}), "
            + (f"sharing {total_jobs} worker(s)" if parallel > 1 else f"{per_target} worker(s)"))

        def tick(r: dict[str, Any]) -> None:
            say(f"  [{int(time.time() - started):>5}s] {t['id']}: {r.get('id')} {r.get('status')}"
                + (f" (depth {r.get('effective_depth')})" if r.get("effective_depth") else ""))
        try:
            results = run_all(tman, None, None, None, per_target, None, quiet=True, with_review=True,
                              progress=tick, properties=own.get(t["id"]),
                              merge_previous=bool(own.get(t["id"])))
        except FvError as exc:
            if str(exc).startswith("BACKEND_UNAVAILABLE") or type(exc).__name__ == "BackendUnavailable":
                raise
            t.setdefault("errors", []).append(f"run: {exc}")
            return
        t["run"] = {"overall": results["summary"]["overall"],
                    "statuses": results["summary"].get("statuses"),
                    "backend": (results.get("backend") or {}).get("name"),
                    "preview": True}

    prev = os.environ.get("FV_PREVIEW_RUN")
    os.environ["FV_PREVIEW_RUN"] = "1"
    prev_jobs = os.environ.get("FV_CONCURRENT_JOBS")
    os.environ["FV_CONCURRENT_JOBS"] = str(total_jobs)
    from fv_run import set_shared_slots
    set_shared_slots(total_jobs if parallel > 1 else None)
    try:
        if parallel == 1:
            for t in runnable:
                one(t)
        else:
            with ThreadPoolExecutor(max_workers=parallel) as pool:
                for fut in [pool.submit(one, t) for t in runnable]:
                    fut.result()
    finally:
        if prev is None:
            os.environ.pop("FV_PREVIEW_RUN", None)
        else:
            os.environ["FV_PREVIEW_RUN"] = prev
        set_shared_slots(None)
        if prev_jobs is None:
            os.environ.pop("FV_CONCURRENT_JOBS", None)
        else:
            os.environ["FV_CONCURRENT_JOBS"] = prev_jobs
    sys.stdout.flush()


def refresh_cdc(manifest: dict[str, Any]) -> None:
    """Re-run the structural clock/reset-domain analysis when the saved cdc.json is missing
    or was built from other inputs: other RTL, design settings or another build of the RTL
    frontend (S-022-6; after a q3aformal upgrade a kept cdc.json still carried the old
    frontend's rejection or clock-schedule warning)."""
    reports = Path(manifest["_paths"]["reports"])
    try:
        from fv_domains import analyze as analyze_domains, cdc_is_stale
        if not cdc_is_stale(manifest, reports / "cdc.json"):
            return
        analyze_domains(manifest, write=True)
    except Exception as exc:  # noqa: BLE001 - structural CDC is informative here
        write_json(reports / "cdc.json", {"schema_version": "1.0", "error": str(exc), "crossings": []})


def frontend_backend_blocker(manifest: dict[str, Any]) -> str:
    """The q3aformal rejection the RTL frontend already saw, as a pre-run warning.

    The frontend lowers the design top with the event-mask profile (the profile the
    q3aformal backend uses for targets with several clocks or an asynchronous reset).
    When that fails on an RTL construct, every such target will end ERROR; say so
    before a run spends one tool call per property to find out.
    """
    path = Path(manifest["_paths"]["reports"]) / "cdc.json"
    try:
        cc = ((read_json(path).get("frontend") or {}).get("cross_check") or {}) if path.is_file() else {}
    except FvError:
        return ""
    reason = str(cc.get("reason") or "")
    if cc.get("status") == "DISAGREES":
        mism = [str(m) for m in cc.get("mismatches") or []]
        return ("q3aformal's event schedule clocks registers differently from the RTL dataflow ("
                + "; ".join(mism[:3]) + (" ..." if len(mism) > 3 else "")
                + "). q3aformal gives a clock net driven by a continuous assignment (e.g. "
                "`assign w_clk = i_clk;`) its own independent event, so checks across it can "
                "FAIL falsely: confirm every q3aformal FAIL on the SymbiYosys backend (see cdc.md)")
    if cc.get("status") != "SKIPPED" or "could not lower" not in reason:
        return ""
    msg = reason.split(": ", 1)[-1][:240]
    source = _source_line_at(manifest, msg)
    if source:
        msg += f"; the source there is `{source[:80]}`"
        if re.match(r"initial\b", source):
            # q3aformal names generate constructs here, but the construct is the initial block.
            return ("q3aformal rejected the RTL in its event-mask profile (" + msg + "). The construct is "
                    "an `initial` block (a simulation-time check such as `if (...) $fatal`): the event-mask "
                    "profile rejects it, although the message names generate constructs. Targets with an "
                    "asynchronous reset or several clocks whose modules contain it (also targets checked "
                    "inside such a module) will end ERROR on the q3aformal backend. The same check written at elaboration time, a generate "
                    "`if (cond) begin : g_chk $fatal(...); end` outside any procedural block, is accepted: "
                    "ask the RTL owner for that form, choose a target below this module, or run that "
                    "target on another backend (see cdc.md)")
    return ("q3aformal rejected the RTL in its event-mask profile (" + msg
            + "). Targets with an asynchronous reset or several clocks whose modules contain this "
            "construct (also targets checked inside such a module) will end ERROR on the q3aformal backend: choose a target below the construct, "
            "ask the RTL owner, or run that target on another backend (see cdc.md)")


def _source_line_at(manifest: dict[str, Any], message: str) -> str:
    """The stripped RTL line a tool diagnostic `file:line[:col]` points at, or ''."""
    m = re.search(r"([A-Za-z0-9_.\-/]+\.s?v[h]?):(\d+)(?::\d+)?", message)
    if not m:
        return ""
    name, line = Path(m.group(1)).name, int(m.group(2))
    try:
        from fv_common import source_files
        files = [p for p in source_files(manifest)["sources"] if p.name == name]
        if len(files) != 1:
            return ""
        lines = files[0].read_text(encoding="utf-8", errors="replace").splitlines()
    except (FvError, OSError, KeyError):
        return ""
    return lines[line - 1].strip() if 0 < line <= len(lines) else ""


def analyze(manifest: dict[str, Any], quiet: bool = False, build: bool = True,
            run: bool = False, backend: str | None = None, jobs: int | None = None,
            only: list[str] | None = None, properties: list[str] | None = None) -> dict[str, Any]:
    analysis = load(manifest)
    res, extra = validate(manifest, analysis)
    refresh_cdc(manifest)        # the warning below must not come from another tool build
    blocker = frontend_backend_blocker(manifest)
    if blocker:
        res.warn("BACKEND_CLOCK_MISMATCH" if blocker.startswith("q3aformal's event schedule")
                 else "BACKEND_REJECTS_RTL", "design", blocker)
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
        if only:
            unknown = set(only) - {t["id"] for t in targets_out}
            if unknown:
                raise FvError("unknown target(s): " + ", ".join(sorted(unknown)))
        run_targets(manifest, analysis, [t for t in targets_out if not only or t["id"] in only],
                    backend, jobs, quiet, properties=properties)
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


def baseline_path(manifest: dict[str, Any], tid: str) -> Path:
    """Committed regression baseline of one verification target."""
    return project_root(manifest) / "formal" / "regression" / f"{tid}.json"


def _regress_target(manifest: dict[str, Any], tman: dict[str, Any], tid: str,
                    update: bool) -> dict[str, Any]:
    from fv_regress import regress_design
    bpath = baseline_path(manifest, tid)
    if not bpath.is_file() and not update:
        return {"overall": "NO_BASELINE",
                "note": "no baseline yet: create it with `fv.py all --update-baseline` after a clean run"}
    try:
        doc = regress_design(tman, baseline_path=bpath, update=update, quiet=True)
    except FvError as exc:
        return {"overall": "ERROR", "error": str(exc)}
    out = {"overall": "CREATED" if doc.get("baseline_created") else doc.get("overall"),
           "baseline": rel_to(project_root(manifest), bpath),
           "changes": (doc.get("summary") or {}).get("properties")}
    if doc.get("update_refused"):
        out["update_refused"] = doc["update_refused"]
    return out


def run_all_targets(manifest: dict[str, Any], backend: str | None = None, jobs: int | None = None,
                    quiet: bool = False, update_baseline: bool = False,
                    regress: bool = True) -> dict[str, Any]:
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
        if regress:
            t["run"]["regression"] = _regress_target(manifest, tman, t["id"], update_baseline)
    res, extra = validate(manifest, analysis)
    artifacts = build_reports(manifest, analysis, res, extra, targets)
    overall = "PASS" if all((t.get("run") or {}).get("overall") == "PASS"
                            and ((t.get("run") or {}).get("regression") or {}).get("overall")
                            not in ("FAIL", "ERROR")
                            for t in targets if t.get("properties")) else "FAIL"
    return {"overall": overall, "targets": targets, "artifacts": artifacts}
