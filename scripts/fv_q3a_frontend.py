"""Q3AFORMAL as the RTL frontend (the default: no Yosys needed to read the RTL).

Everything the skill needs to *read* the RTL comes from Q3AFORMAL:

* ``--elaborate-project``: resolved parameters, top ports with exact widths,
  signals, the instance hierarchy with resolved connections and the selected
  generate branches.  This gives the design interface (``prepare``), the module
  inventory and the black-box list (``analyze``), and the hierarchy for the
  domain analysis.
* ``--preprocess-project``: the macro-expanded token stream.  A structural
  dataflow pass over it (procedural blocks, continuous assignments, declaration
  initialisers), stitched together through the elaborated hierarchy, gives the
  flattened register graph that the clock/reset-domain and CDC analysis reads
  (``fv_domains.analyze_module``).
* ``dev-check-events`` (free event-mask profile): when Q3AFORMAL can lower the
  whole design, its event schedule lists every state element with its clock
  domain and asynchronous reset.  It cross-checks the dataflow pass; any
  disagreement is reported, never hidden.

The dataflow pass is structural and works at signal granularity, not per bit.
It locates clocks, resets and crossings; it proves nothing.

Modules instantiated without RTL are elaborated against generated stubs
(inputs only, widths taken from Q3AFORMAL's width diagnostics) so the rest of
the design can still be read; they are reported as black boxes.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, NamedTuple

from fv_common import FvError, project_root, source_files

PROFILE_ELAB = "Q3A-FOUR-STATE-DEVELOPMENT"     # elaborates async resets and several clocks
PROFILE_EVENT = "Q3A-FREE-EVENT-MASK-SYNTHESIS-DEVELOPMENT"
MAX_STUB_ROUNDS = 64
STUB_FILE = "src/__fv_blackbox_stubs.sv"
PROBE_FILE = "src/__fv_frontend_probe.sv"

KEYWORDS = {
    "accept_on", "alias", "always", "always_comb", "always_ff", "always_latch", "and", "assert",
    "assign", "assume", "automatic", "before", "begin", "bind", "bins", "binsof", "bit", "break",
    "buf", "bufif0", "bufif1", "byte", "case", "casex", "casez", "cell", "chandle", "checker",
    "class", "clocking", "cmos", "config", "const", "constraint", "context", "continue", "cover",
    "covergroup", "coverpoint", "cross", "deassign", "default", "defparam", "design", "disable",
    "dist", "do", "edge", "else", "end", "endcase", "endchecker", "endclass", "endclocking",
    "endconfig", "endfunction", "endgenerate", "endgroup", "endinterface", "endmodule",
    "endpackage", "endprimitive", "endprogram", "endproperty", "endspecify", "endsequence",
    "endtable", "endtask", "enum", "event", "eventually", "expect", "export", "extends", "extern",
    "final", "first_match", "for", "force", "foreach", "forever", "fork", "forkjoin", "function",
    "generate", "genvar", "global", "highz0", "highz1", "if", "iff", "ifnone", "ignore_bins",
    "illegal_bins", "implements", "implies", "import", "incdir", "include", "initial", "inout",
    "input", "inside", "instance", "int", "integer", "interconnect", "interface", "intersect",
    "join", "join_any", "join_none", "large", "let", "liblist", "library", "local", "localparam",
    "logic", "longint", "macromodule", "matches", "medium", "modport", "module", "nand",
    "negedge", "nettype", "new", "nexttime", "nmos", "nor", "noshowcancelled", "not", "notif0",
    "notif1", "null", "or", "output", "package", "packed", "parameter", "pmos", "posedge",
    "primitive", "priority", "program", "property", "protected", "pull0", "pull1", "pulldown",
    "pullup", "pulsestyle_ondetect", "pulsestyle_onevent", "pure", "rand", "randc", "randcase",
    "randsequence", "rcmos", "real", "realtime", "ref", "reg", "reject_on", "release", "repeat",
    "restrict", "return", "rnmos", "rpmos", "rtran", "rtranif0", "rtranif1", "s_always",
    "s_eventually", "s_nexttime", "s_until", "s_until_with", "scalared", "sequence", "shortint",
    "shortreal", "showcancelled", "signed", "small", "soft", "solve", "specify", "specparam",
    "static", "string", "strong", "strong0", "strong1", "struct", "super", "supply0", "supply1",
    "sync_accept_on", "sync_reject_on", "table", "tagged", "task", "this", "throughout", "time",
    "timeprecision", "timeunit", "tran", "tranif0", "tranif1", "tri", "tri0", "tri1", "triand",
    "trior", "trireg", "type", "typedef", "union", "unique", "unique0", "unsigned", "until",
    "until_with", "untyped", "use", "uwire", "var", "vectored", "virtual", "void", "wait",
    "wait_order", "wand", "weak", "weak0", "weak1", "while", "wildcard", "wire", "with", "within",
    "wor", "xnor", "xor",
}
DECL_KW = {"wire", "logic", "reg", "bit", "var", "tri", "tri0", "tri1", "wand", "wor", "uwire",
           "integer", "int", "shortint", "longint", "byte", "time", "supply0", "supply1",
           "trireg", "triand", "trior"}
SKIP_TO_SEMI = {"parameter", "localparam", "typedef", "genvar", "import", "export", "defparam",
                "timeunit", "timeprecision", "default", "let", "nettype", "specparam", "input",
                "output", "inout", "ref", "bind", "alias"}
BLOCK_SKIP = {"function": "endfunction", "task": "endtask", "property": "endproperty",
              "sequence": "endsequence", "clocking": "endclocking", "covergroup": "endgroup",
              "specify": "endspecify", "checker": "endchecker", "class": "endclass",
              "interface": "endinterface", "program": "endprogram", "table": "endtable",
              "primitive": "endprimitive"}
ASSIGN_OPS = {"=", "<=", "+=", "-=", "*=", "/=", "%=", "&=", "|=", "^=", "<<=", ">>=",
              "<<<=", ">>>="}
OPEN = {"(": ")", "[": "]", "{": "}"}


class Tok(NamedTuple):
    text: str
    kind: str
    file: str
    line: int


# -- executable, staging ---------------------------------------------------------------------------

def executable(manifest: dict[str, Any]) -> str:
    from fv_tools import frontend_executable
    return frontend_executable(manifest)


def _work_dir(manifest: dict[str, Any]) -> Path:
    paths = manifest.get("_paths") or {}
    if paths.get("build"):
        base = Path(paths["build"])
    elif paths.get("interface"):
        base = Path(paths["interface"]).parent.parent / "build"
    else:
        base = project_root(manifest) / "formal" / "build"
    return base / "frontend"


def _drop_stale_stages(current: Path, top: str) -> None:
    """Delete older staging copies of the RTL for the same top (other sources/defines).

    Each stage is a full copy of the source set; keeping every historical one is
    how a project grows without bound.
    """
    parent = current.parent
    if not parent.is_dir():
        return
    for d in parent.iterdir():
        if d == current or not d.is_dir():
            continue
        tops = set()
        for m in d.glob("*.q3a"):
            try:
                for line in m.read_text(encoding="utf-8").splitlines():
                    if line.startswith("top "):
                        tops.add(line.split(None, 1)[1].strip())
            except OSError:
                pass
        if top in tops or not tops:
            shutil.rmtree(d, ignore_errors=True)


class Stage:
    """A Q3AFORMAL project root holding a copy of the RTL source set.

    Q3AFORMAL manifests take project-relative paths only, so the sources are
    copied (never modified) under ``formal/build/frontend/<key>/``.
    """

    def __init__(self, manifest: dict[str, Any], top: str | None = None):
        self.manifest = manifest
        self.top = top or str(manifest.get("top") or "")
        if not self.top:
            raise FvError("design manifest has no `top` module")
        src = source_files(manifest)
        if src["missing"]:
            raise FvError("missing RTL source(s): " + ", ".join(src["missing"]))
        if not src["sources"]:
            raise FvError("design manifest has no RTL sources")
        self.exe = executable(manifest)
        from fv_q3aformal import prune_sources
        kept, self.pruned = prune_sources(list(src["sources"]), self.top)
        self.defines = list(src["defines"])
        h = hashlib.sha256()
        for p in kept:
            h.update(str(p).encode())
            try:
                h.update(p.read_bytes())
            except OSError:
                pass
        for item in [*map(str, src["include_dirs"]), *self.defines, self.top]:
            h.update(item.encode())
        self.root = _work_dir(manifest) / h.hexdigest()[:16]
        _drop_stale_stages(self.root, self.top)
        self.origin: dict[str, str] = {}
        self.sources: list[str] = []
        self.includes: list[str] = []
        if self.root.exists():
            shutil.rmtree(self.root)
        (self.root / "src").mkdir(parents=True)
        used: set[str] = set()
        for p in kept:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", p.name)
            stem, suf = Path(name).stem, Path(name).suffix
            i = 2
            while name in used:
                name = f"{stem}_{i}{suf}"
                i += 1
            used.add(name)
            shutil.copy2(p, self.root / "src" / name)
            rel = f"src/{name}"
            self.sources.append(rel)
            self.origin[rel] = str(p)
            for hdr in p.parent.iterdir():
                if hdr.suffix in (".vh", ".svh", ".h", ".inc") and hdr.name not in used:
                    shutil.copy2(hdr, self.root / "src" / hdr.name)
                    used.add(hdr.name)
        for i, d in enumerate(src["include_dirs"]):
            if Path(d).is_dir():
                shutil.copytree(d, self.root / "inc" / f"d{i}")
                self.includes.append(f"inc/d{i}")
        self.stubs: dict[str, dict[str, Any]] = {}
        self._tokens: list[list[Tok]] | None = None
        self._elab_cache: dict[str, dict[str, Any]] = {}

    # -- manifests and commands --------------------------------------------------------------
    def write_manifest(self, name: str, top: str, params: dict[str, Any] | None = None,
                       profile: str = PROFILE_ELAB, extra: list[str] | None = None) -> Path:
        lines = ["Q3AFORMAL_PROJECT 2", f"top {top}"]
        for k, v in (params or {}).items():
            lines.append(f"parameter {k} {v}")
        for d in self.defines:
            n, _, v = str(d).partition("=")
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", n.strip()):
                lines.append(f"define {n.strip()} {v.strip()}".rstrip())
        lines += [f'include_dir "{i}"' for i in self.includes]
        lines += [f'source systemverilog "{s}"' for s in self.sources]
        if self.stubs:
            (self.root / STUB_FILE).write_text(self._stub_text(), encoding="utf-8")
            lines.append(f'source systemverilog "{STUB_FILE}"')
        lines += [f'source systemverilog "{s}"' for s in extra or []]
        lines.append(f"option profile {profile}")
        path = self.root / f"{name}.q3a"
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def run(self, argv: list[str], timeout_s: int = 300) -> dict[str, Any]:
        try:
            proc = subprocess.run([self.exe, *argv], cwd=str(self.root), capture_output=True,
                                  text=True, timeout=timeout_s)
            return {"rc": proc.returncode, "out": proc.stdout or "", "err": proc.stderr or "",
                    "timed_out": False}
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            return {"rc": None, "out": out, "err": "timeout", "timed_out": True}

    def where(self, file: str, line: int) -> str:
        return f"{self.origin.get(file, file)}:{line}"

    # -- black-box stubs ---------------------------------------------------------------------
    def _stub_text(self) -> str:
        out = ["// Generated by formal-sva: black-box stubs for modules with no RTL.",
               "// Connected ports are inputs, so the parent nets stay unconstrained;",
               "// ports left open are outputs.  Not part of the design."]
        for name, st in sorted(self.stubs.items()):
            params = ", ".join(f"parameter {p} = 0" for p in st["parameters"])
            outs = set(st.get("outputs") or [])
            ports = ", ".join(f"{'output' if p in outs else 'input'} logic "
                              + (f"[{w - 1}:0] {p}" if w > 1 else p)
                              for p, w in st["ports"].items())
            out.append(f"module {name}{' #(' + params + ')' if params else ''}({ports});")
            out.append("endmodule")
        return "\n".join(out) + "\n"

    def add_stub(self, name: str) -> None:
        ports: dict[str, int] = {}
        open_ports: dict[str, bool] = {}
        params: list[str] = []
        insts: list[str] = []
        for toks in self.tokens():
            for i, t in enumerate(toks):
                if t.text != name or t.kind != "identifier":
                    continue
                if i > 0 and toks[i - 1].text in ("module", "macromodule", "endmodule", "."):
                    continue
                k = i + 1
                if k < len(toks) and toks[k].text == "#":
                    j = _match_from(toks, k + 1)
                    params += [toks[m + 1].text for m in range(k + 2, j)
                               if toks[m].text == "." and toks[m + 1].kind == "identifier"]
                    k = j + 1
                if k >= len(toks) or toks[k].kind != "identifier":
                    continue
                insts.append(toks[k].text)
                k += 1
                while k < len(toks) and toks[k].text == "[":
                    k = _match_from(toks, k) + 1
                if k >= len(toks) or toks[k].text != "(":
                    continue
                j = _match_from(toks, k)
                named = [m for m in range(k + 1, j)
                         if toks[m].text == "." and toks[m + 1].kind == "identifier"
                         and _depth_at(toks, k, m) == 1]
                if not named and j > k + 1:
                    raise FvError(f"module {name!r} has no RTL and is instantiated with positional "
                                  "port connections; add its RTL (or a model) to design.json rtl.sources")
                for m in named:
                    p = toks[m + 1].text
                    ports.setdefault(p, 1)
                    # `.P()` left open: only an output may be open.
                    is_open = toks[m + 2].text == "(" and toks[m + 3].text == ")"
                    open_ports[p] = open_ports.get(p, True) and is_open
        self.stubs[name] = {"ports": ports, "parameters": sorted(set(params)), "instances": insts,
                            "outputs": sorted(p for p, o in open_ports.items() if o)}

    def fix_stub_width(self, inst: str, port: str, width: int) -> bool:
        for st in self.stubs.values():
            if inst in st["instances"] and port in st["ports"]:
                if st["ports"][port] != 1 and st["ports"][port] != width:
                    raise FvError(f"black box instance {inst!r} port {port!r} is connected with "
                                  "different widths in different places; add the module's RTL")
                st["ports"][port] = width
                return True
        return False

    # -- tokens --------------------------------------------------------------------------------
    def tokens(self) -> list[list[Tok]]:
        if self._tokens is None:
            m = self.write_manifest("preprocess", self.top)
            res = self.run(["--preprocess-project", str(m)])
            if res["rc"] != 0:
                raise FvError("Q3AFORMAL could not preprocess the RTL:\n" + _error(res))
            try:
                doc = json.loads(res["out"])
            except json.JSONDecodeError as exc:
                raise FvError(f"Q3AFORMAL --preprocess-project returned invalid JSON: {exc}")
            units = []
            for u in doc.get("units") or []:
                toks = []
                for t in u.get("tokens") or []:
                    if t.get("kind") == "end":
                        continue
                    loc = t.get("location") or {}
                    toks.append(Tok(str(t.get("text") or ""), str(t.get("kind") or ""),
                                    str(loc.get("file") or u.get("path") or ""), int(loc.get("line") or 0)))
                units.append(toks)
            self._tokens = units
        return self._tokens


def _error(res: dict[str, Any]) -> str:
    text = (res.get("err") or "") + "\n" + (res.get("out") or "")
    lines = [ln for ln in text.splitlines() if "ERROR" in ln or "error" in ln]
    return "\n".join(lines[:20]) or text.strip()[-2000:]


def _match_from(toks: list[Tok], i: int) -> int:
    """Index of the bracket closing toks[i]."""
    close = OPEN.get(toks[i].text)
    if not close:
        return i
    depth = 0
    for k in range(i, len(toks)):
        t = toks[k].text
        if t in OPEN:
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
            if depth == 0:
                return k
    return len(toks) - 1


def _depth_at(toks: list[Tok], start: int, pos: int) -> int:
    depth = 0
    for k in range(start, pos):
        if toks[k].text in OPEN:
            depth += 1
        elif toks[k].text in (")", "]", "}"):
            depth -= 1
    return depth


# -- elaboration -------------------------------------------------------------------------------------

_ELAB_PARAM = re.compile(r"^(parameter|localparam) (\S+) value=(\S+)")
_ELAB_PORT = re.compile(r"^port (input|output|inout) (\S+) width=(\d+)(?:.*signed=(\d))?")
_ELAB_SIG = re.compile(r"^signal (\S+) width=(\d+)")
_ELAB_GEN = re.compile(r'^generate (\S+) path="([^"]*)" selected=(\d)(?: iterations=(\d+))?')
_ELAB_CONN = re.compile(r"^connection (\S+) <- (.*) width=(\d+) direction=(\w+)$")


def _value(raw: str) -> Any:
    try:
        return int(raw, 0)
    except ValueError:
        return raw


def parse_elaboration(text: str) -> dict[str, Any]:
    doc: dict[str, Any] = {"top": None, "parameters": {}, "localparams": {}, "ports": [],
                           "signals": {}, "generate": [], "instances": []}
    cur: dict[str, Any] | None = None
    for raw in text.splitlines():
        if raw.startswith("  ") and cur is not None:
            line = raw.strip()
            m = _ELAB_PARAM.match(line)
            if m:
                cur["parameters" if m[1] == "parameter" else "localparams"][m[2]] = _value(m[3])
                continue
            m = _ELAB_PORT.match(line)
            if m:
                cur["ports"].append({"name": m[2], "direction": m[1], "width": int(m[3])})
                continue
            m = _ELAB_CONN.match(line)
            if m:
                cur["connections"].append({"port": m[1], "expr": m[2].strip(), "width": int(m[3]),
                                           "direction": m[4]})
            continue
        line = raw.strip()
        if line.startswith("instance "):
            parts = line.split()
            module = next((p.split("=", 1)[1] for p in parts if p.startswith("module=")), "")
            cur = {"path": parts[1], "module": module, "parameters": {}, "localparams": {},
                   "ports": [], "connections": []}
            doc["instances"].append(cur)
            continue
        cur = None
        if line.startswith("top "):
            doc["top"] = line.split()[1]
            continue
        m = _ELAB_PARAM.match(line)
        if m:
            doc["parameters" if m[1] == "parameter" else "localparams"][m[2]] = _value(m[3])
            continue
        m = _ELAB_PORT.match(line)
        if m:
            doc["ports"].append({"name": m[2], "direction": m[1], "width": int(m[3]),
                                 "signed": m[4] == "1"})
            continue
        m = _ELAB_SIG.match(line)
        if m:
            doc["signals"][m[1]] = int(m[2])
            continue
        m = _ELAB_GEN.match(line)
        if m:
            doc["generate"].append({"kind": m[1], "path": m[2], "selected": m[3] == "1",
                                    "iterations": int(m[4]) if m[4] is not None else None})
    return doc


def elaborate(stage: Stage, top: str | None = None,
              params: dict[str, Any] | None = None) -> dict[str, Any]:
    """Elaborate ``top`` (default: the stage top), stubbing modules that have no RTL."""
    top = top or stage.top
    key = json.dumps([top, sorted((params or {}).items())], default=str)
    if key in stage._elab_cache:
        return stage._elab_cache[key]
    last = ""
    for _ in range(MAX_STUB_ROUNDS):
        m = stage.write_manifest("elaborate", top, params)
        res = stage.run(["--elaborate-project", str(m)])
        if res["rc"] == 0 and "Q3A_ELABORATED" in res["out"]:
            doc = parse_elaboration(res["out"])
            doc["blackboxes"] = sorted(stage.stubs)
            stage._elab_cache[key] = doc
            return doc
        last = _error(res)
        mm = re.search(r"unresolved module '([^']+)'", last)
        if mm and mm.group(1) not in stage.stubs:
            stage.add_stub(mm.group(1))
            continue
        mw = re.search(r"instance '([^']+)' port '([^']+)' connects actual expression .* width (\d+) "
                       r"to formal width (\d+)", last)
        if mw and stage.fix_stub_width(mw.group(1), mw.group(2), int(mw.group(3))):
            continue
        break
    raise FvError(f"Q3AFORMAL could not elaborate {top!r} (frontend):\n{last}")


# -- interface and module inventory --------------------------------------------------------------

def interface_json(manifest: dict[str, Any], top: str, params: dict[str, Any] | None,
                   out_json: Path) -> dict[str, Any]:
    """Top ports in the shape ``fv_design.extract_interface`` reads (Yosys-JSON compatible)."""
    stage = Stage(manifest, top)
    doc = elaborate(stage, top, params)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    ports = {p["name"]: {"direction": p["direction"], "bits": list(range(max(1, p["width"]))),
                         "signed": int(bool(p.get("signed")))} for p in doc["ports"]}
    return {"frontend": "q3aformal", "modules": {top: {"ports": ports}},
            "blackboxes": doc.get("blackboxes") or []}


def _parent(path: str, inst_paths: set[str]) -> str:
    parts = path.split(".")
    for n in range(len(parts) - 1, 0, -1):
        cand = ".".join(parts[:n])
        if cand in inst_paths:
            return cand
    return ""


def modules(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Every module reachable from the top, with its ports and parameters (target candidates)."""
    stage = Stage(manifest)
    doc = elaborate(stage, stage.top, manifest.get("parameters") or None)
    by: dict[str, dict[str, Any]] = {}
    by[stage.top] = {"module": stage.top,
                     "ports": [{"name": p["name"], "direction": p["direction"], "width": p["width"]}
                               for p in doc["ports"]],
                     "parameters": sorted(doc["parameters"]), "submodules": set(), "blackbox": False}
    inst_mod = {i["path"]: i["module"] for i in doc["instances"]}
    paths = set(inst_mod)
    for inst in doc["instances"]:
        mod = inst["module"]
        if mod not in by:
            by[mod] = {"module": mod,
                       "ports": [{"name": p["name"], "direction": p["direction"], "width": p["width"]}
                                 for p in inst["ports"]],
                       "parameters": sorted(inst["parameters"]), "submodules": set(),
                       "blackbox": mod in stage.stubs}
        parent = _parent(inst["path"], paths)
        by[inst_mod[parent] if parent else stage.top]["submodules"].add(mod)
    out = []
    for m in sorted(by.values(), key=lambda x: x["module"]):
        m["submodules"] = sorted(m["submodules"])
        out.append(m)
    defined = {m["module"] for m in out if not m["blackbox"]}
    for m in out:
        m["undefined_submodules"] = [x for x in m["submodules"] if x not in defined]
    return out


# -- structural dataflow over the token stream -----------------------------------------------------

def module_tokens(units: list[list[Tok]]) -> dict[str, list[Tok]]:
    out: dict[str, list[Tok]] = {}
    for toks in units:
        i = 0
        while i < len(toks):
            if toks[i].text in ("module", "macromodule") and i + 1 < len(toks):
                k = i + 1
                if toks[k].text in ("automatic", "static"):
                    k += 1
                name = toks[k].text
                j = k
                while j < len(toks) and toks[j].text != "endmodule":
                    j += 1
                out.setdefault(name, toks[i:j + 1])
                i = j + 1
                continue
            i += 1
    return out


class ModuleFlow:
    """Registers and combinational drivers of one module, at signal granularity."""

    def __init__(self, toks: list[Tok], signals: set[str], gen: list[dict[str, Any]],
                 env: dict[str, int], params: set[str]):
        self.t = toks
        self.n = len(toks)
        self.env = env
        self.params = params
        self.gen_if: dict[int, bool] = {}
        self.gen_for: dict[int, int] = {}
        for g in gen:
            m = re.match(r"^(if|for|case)@(\d+)$", str(g.get("path") or ""))
            if not m:
                continue
            if m[1] == "if":
                self.gen_if[int(m[2])] = bool(g["selected"])
            elif m[1] == "for" and g.get("iterations") is not None:
                self.gen_for[int(m[2])] = int(g["iterations"])
        self.match: dict[int, int] = {}
        stack: list[int] = []
        for k, t in enumerate(toks):
            if t.text in OPEN:
                stack.append(k)
            elif t.text in (")", "]", "}") and stack:
                self.match[stack.pop()] = k
        self.widths: dict[str, int] = {}
        self.memories: set[str] = set()
        self.signals = set(signals) | self._prescan()
        self.signals -= params
        self.flops: dict[str, dict[str, Any]] = {}
        self.comb: dict[str, list[dict[str, Any]]] = defaultdict(list)
        start = self._body_start()
        self.items(start, self.n - 1)

    # -- token helpers -------------------------------------------------------------------------
    def text(self, i: int) -> str:
        return self.t[i].text if 0 <= i < self.n else ""

    def m(self, i: int) -> int:
        return self.match.get(i, i)

    def semi(self, i: int) -> int:
        depth = 0
        while i < self.n:
            t = self.t[i].text
            if t in OPEN:
                depth += 1
            elif t in (")", "]", "}"):
                depth -= 1
            elif t == ";" and depth <= 0:
                return i
            elif t in ("endmodule",) and depth <= 0:
                return i
            i += 1
        return self.n - 1

    def label(self, i: int) -> int:
        return i + 2 if self.text(i) == ":" else i

    def block_end(self, i: int, open_kw: str, close_kws: tuple[str, ...]) -> int:
        depth = 0
        for k in range(i, self.n):
            t = self.t[k].text
            if t == open_kw:
                depth += 1
            elif t in close_kws:
                depth -= 1
                if depth == 0:
                    return k
        return self.n - 1

    def _body_start(self) -> int:
        i = 2
        if self.text(i) == "import":
            i = self.semi(i) + 1
        if self.text(i) == "#":
            i = self.m(i + 1) + 1
        if self.text(i) == "(":
            i = self.m(i) + 1
        return self.semi(i) + 1

    def _prescan(self) -> set[str]:
        names: set[str] = set()
        for k, t in enumerate(self.t):
            if t.text in DECL_KW or t.text in ("input", "output", "inout"):
                j = k + 1
                while j < self.n and self.t[j].text not in (";", ")"):
                    tj = self.t[j]
                    if tj.text in OPEN:
                        j = self.m(j) + 1 if j in self.match else j + 1
                        continue
                    if tj.text == "=":
                        while j < self.n and self.t[j].text not in (",", ";"):
                            j = (self.m(j) + 1) if self.t[j].text in OPEN else j + 1
                        continue
                    nxt = self.text(j + 1)
                    if tj.kind == "identifier" and tj.text not in KEYWORDS and nxt in (",", ";", "=", "[", ")"):
                        names.add(tj.text)
                        self._record_width(k, j, tj.text)
                        if nxt == "[" and t.text in DECL_KW:
                            self.memories.add(tj.text)      # unpacked array: a memory, as in Yosys
                    j += 1
        return names

    def _record_width(self, start: int, pos: int, name: str) -> None:
        from fv_design import const_eval
        width = 1
        k = start + 1
        found = False
        while k < pos:
            if self.t[k].text == "[":
                e = self.m(k)
                inner = [x.text for x in self.t[k + 1:e]]
                if ":" in inner:
                    c = inner.index(":")
                    hi = const_eval(" ".join(inner[:c]), self.env)
                    lo = const_eval(" ".join(inner[c + 1:]), self.env)
                    if hi is None or lo is None:
                        return
                    width *= abs(hi - lo) + 1
                    found = True
                k = e + 1
                continue
            if self.t[k].kind == "identifier" and self.t[k].text not in KEYWORDS and found:
                break
            k += 1
        if found:
            self.widths.setdefault(name, width)

    def fold(self, i: int, j: int) -> tuple[int, int]:
        """Narrow ``cond ? a : b`` to the selected branch when ``cond`` is a constant
        (parameters only), as elaboration does: ``assign clk = P ? c1 : c2``."""
        return _fold(self.t, i, j, self.env, self.ids, self.m)

    def ids(self, i: int, j: int) -> set[str]:
        out: set[str] = set()
        for k in range(max(i, 0), min(j, self.n)):
            tk = self.t[k]
            if tk.kind != "identifier" or tk.text in KEYWORDS or tk.text.startswith("$"):
                continue
            if self.text(k - 1) in (".", "::") or self.text(k + 1) == "::":
                continue
            if tk.text in self.signals:
                out.add(tk.text)
        return out

    def pure(self, i: int, j: int) -> tuple[str, bool] | None:
        """``(signal, inverted)`` when tokens[i:j] only copy (or invert) one signal."""
        inv = False
        while i < j and self.text(i) in ("~", "!"):
            inv = not inv
            i += 1
        while i < j and self.text(i) == "(" and self.m(i) == j - 1:
            i += 1
            j -= 1
        if i < j and self.t[i].kind == "identifier" and self.t[i].text in self.signals:
            name = self.t[i].text
            k = i + 1
            while k < j and self.text(k) in ("[", "."):
                if self.text(k) == "[":
                    e = self.m(k)
                    if self.ids(k + 1, e):
                        return None
                    k = e + 1
                else:
                    k += 2
            if k == j:
                return name, inv
        return None

    # -- module items ----------------------------------------------------------------------------
    def items(self, i: int, end: int) -> None:
        while i < end:
            t = self.text(i)
            if t in ("generate", "endgenerate", ";"):
                i += 1
            elif t == "begin" or t == "end":
                i = self.label(i + 1)
            elif t == "assign":
                k = self.semi(i)
                j = i + 1
                if self.text(j) == "(":
                    j = self.m(j) + 1
                if self.text(j) == "#":
                    j = (self.m(j + 1) + 1) if self.text(j + 1) == "(" else j + 2
                self._cont_assign(j, k)
                i = k + 1
            elif t in ("always", "always_ff", "always_comb", "always_latch"):
                i = self._always(i)
            elif t in ("initial", "final"):
                i = self.stmt(i + 1, [], None)
            elif t in BLOCK_SKIP:
                i = self.block_end(i, t, (BLOCK_SKIP[t],)) + 1
                i = self.label(i)
            elif t == "if":
                line = self.t[i].line
                j = self.m(i + 1)
                sel = self.gen_if.get(line)
                then_end = self.item_end(j + 1)
                if sel is not False:
                    self.items(j + 1, then_end)
                if self.text(then_end) == "else":
                    else_end = self.item_end(then_end + 1)
                    if sel is not True:
                        self.items(then_end + 1, else_end)
                    i = else_end
                else:
                    i = then_end
            elif t == "for":
                line = self.t[i].line
                j = self.m(i + 1)
                body_end = self.item_end(j + 1)
                if self.gen_for.get(line, 1) != 0:
                    self.items(j + 1, body_end)
                i = body_end
            elif t == "case":
                j = self.m(i + 1)
                k = j + 1
                stop = self.block_end(i, "case", ("endcase",))
                while k < stop:
                    if self.text(k) == "default":
                        k = k + 2 if self.text(k + 1) == ":" else k + 1
                    else:
                        k = self._colon(k) + 1
                    e = self.item_end(k)
                    self.items(k, e)
                    k = e
                i = stop + 1
            elif t in SKIP_TO_SEMI:
                i = self.semi(i) + 1
            elif t in DECL_KW or (self.t[i].kind == "identifier" and t not in KEYWORDS
                                   and i + 1 < self.n and self.t[i + 1].kind == "identifier"
                                   and self.text(i + 2) in (";", ",", "=")):
                k = self.semi(i)
                self._decl(i, k)
                i = k + 1
            else:
                i = self.semi(i) + 1

    def item_end(self, i: int) -> int:
        """Exclusive end of the module item (or generate body) starting at i."""
        t = self.text(i)
        if t == "begin":
            return self.label(self.block_end(i, "begin", ("end",)) + 1)
        if t == "if":
            k = self.item_end(self.m(i + 1) + 1)
            return self.item_end(k + 1) if self.text(k) == "else" else k
        if t == "for":
            return self.item_end(self.m(i + 1) + 1)
        if t == "case":
            return self.block_end(i, "case", ("endcase",)) + 1
        if t in ("always", "always_ff", "always_comb", "always_latch"):
            return self._always(i, record=False)
        if t in ("initial", "final"):
            return self.stmt(i + 1, [], None)
        if t in BLOCK_SKIP:
            return self.label(self.block_end(i, t, (BLOCK_SKIP[t],)) + 1)
        return self.semi(i) + 1

    def _colon(self, k: int) -> int:
        depth = 0
        while k < self.n:
            t = self.t[k].text
            if t in OPEN:
                depth += 1
            elif t in (")", "]", "}"):
                depth -= 1
            elif t == ":" and depth == 0:
                return k
            k += 1
        return self.n - 1

    def _split(self, i: int, j: int, sep: str = ",") -> list[tuple[int, int]]:
        parts, depth, s = [], 0, i
        for k in range(i, j):
            t = self.t[k].text
            if t in OPEN:
                depth += 1
            elif t in (")", "]", "}"):
                depth -= 1
            elif t == sep and depth == 0:
                parts.append((s, k))
                s = k + 1
        parts.append((s, j))
        return parts

    def _cont_assign(self, i: int, k: int) -> None:
        for a, b in self._split(i, k):
            p = next((x for x in range(a, b) if self.text(x) == "=" and _depth(self, a, x) == 0), None)
            if p is None:
                continue
            self._record_comb(self._assignment(a, p, b, []), self.t[a].line)

    def _decl(self, i: int, k: int) -> None:
        for a, b in self._split(i, k):
            p = next((x for x in range(a, b) if self.text(x) == "=" and _depth(self, a, x) == 0), None)
            if p is None:
                continue
            name_idx = p - 1
            while name_idx > a and self.text(name_idx) == "]":
                name_idx = next((x for x in range(name_idx, a - 1, -1)
                                 if self.text(x) == "[" and self.m(x) == name_idx), a) - 1
            if self.t[name_idx].kind != "identifier":
                continue
            name = self.t[name_idx].text
            self.signals.add(name)
            x, y = self.fold(p + 1, b)
            self.comb[name].append({"ids": self.ids(x, y), "pure": self.pure(x, y), "line": self.t[a].line})

    # -- procedural blocks -------------------------------------------------------------------------
    def _always(self, i: int, record: bool = True) -> int:
        kw = self.text(i)
        k = i + 1
        comb = kw in ("always_comb", "always_latch")
        events: list[tuple[str | None, str]] = []
        if self.text(k) == "@":
            k += 1
            if self.text(k) == "*":
                comb = True
                k += 1
            elif self.text(k) == "(":
                j = self.m(k)
                if j == k + 2 and self.text(k + 1) == "*":
                    comb = True
                else:
                    events = self._events(k + 1, j)
                k = j + 1
            else:
                events = [(None, self.text(k))]
                k += 1
        edge_events = [e for e in events if e[0]]
        if not record:
            return self.stmt(k, [], None)
        if edge_events and not comb:
            return self._ff(k, edge_events, self.t[i])
        collected: list[dict[str, Any]] = []
        end = self.stmt(k, [], collected.append)
        for a in collected:
            self._record_comb(a, a["line"])
        return end

    def _events(self, i: int, j: int) -> list[tuple[str | None, str]]:
        out: list[tuple[str | None, str]] = []
        for a, b in self._split(i, j):
            sub = [(a, b)]
            parts = []
            for s, e in sub:
                st = s
                for x in range(s, e):
                    if self.text(x) == "or" and _depth(self, s, x) == 0:
                        parts.append((st, x))
                        st = x + 1
                parts.append((st, e))
            for s, e in parts:
                edge = None
                if self.text(s) in ("posedge", "negedge", "edge"):
                    edge = self.text(s)
                    s += 1
                names = [self.t[x].text for x in range(s, e) if self.t[x].kind == "identifier"
                         and self.t[x].text not in KEYWORDS and self.text(x - 1) != "."]
                if names:
                    out.append((edge, names[0]))
        return out

    def _first_if(self, k: int) -> int | None:
        """The top-level ``if`` when the block body is just ``if ... else ...``."""
        if self.text(k) == "if":
            return k
        if self.text(k) == "begin":
            j = self.label(k + 1)
            if self.text(j) in ("unique", "unique0", "priority"):
                j += 1
            if self.text(j) == "if":
                after = self.stmt(j, [], None)
                if self.text(after) == "end":
                    return j
        if self.text(k) in ("unique", "unique0", "priority") and self.text(k + 1) == "if":
            return k + 1
        return None

    def _ff(self, k: int, events: list[tuple[str | None, str]], at: Tok) -> int:
        assigns: list[dict[str, Any]] = []
        end = self.stmt(k, [], assigns.append)
        first_if = self._first_if(k)
        arst: list[tuple[str, str]] = []
        srst: tuple[str, str] | None = None
        reset_if: int | None = None
        cond_ids: set[str] = set()
        if first_if is not None:
            cond_ids = self.ids(first_if + 2, self.m(first_if + 1))
            if len(events) > 1:
                arst = [(n, "low" if e == "negedge" else "high") for e, n in events if n in cond_ids]
        arst_names = {n for n, _ in arst}
        clocks = [(e, n) for e, n in events if n not in arst_names]
        edge, clock = clocks[0] if clocks else events[0]
        if arst:
            reset_if = first_if
        elif first_if is not None:
            j = self.m(first_if + 1)
            p = self.pure(first_if + 2, j)
            branch = [a for a in assigns if a["conds"] and a["conds"][0][1] == first_if
                      and a["conds"][0][2] == "then"]
            has_else = any(a["conds"] and a["conds"][0][1] == first_if and a["conds"][0][2] == "else"
                           for a in assigns)
            # `if (rst) q <= 0; else ...`: an enable without an else branch is not a reset.
            if p and branch and has_else and all(not a["rhs"] and not a["idx"] for a in branch):
                inner = [x.text for x in self.t[first_if + 2:j]]
                srst = (p[0], _sync_polarity(inner, p[1]))
                reset_if = first_if
        rst_names = arst_names | ({srst[0]} if srst else set())
        data: dict[str, list[dict[str, Any]]] = defaultdict(list)
        reset_only: set[str] = set()
        for a in assigns:
            conds = list(a["conds"])
            if reset_if is not None and conds and conds[0][1] == reset_if:
                if conds[0][2] == "then":
                    reset_only.update(a["targets"])
                    continue
                conds = conds[1:]
            cids = set().union(*[c[0] for c in conds]) - rst_names if conds else set()
            rec = {"rhs": a["rhs"] - rst_names, "idx": a["idx"] - rst_names, "pure": a["pure"],
                   "cond": cids, "cond_pure": (self._cond_pure(conds) if len(conds) == 1 else None),
                   "line": a["line"]}
            for tgt in a["targets"]:
                data[tgt].append(rec)
        for tgt in set(data) | reset_only:
            f = self.flops.setdefault(tgt, {"clock": clock, "edge": edge or "posedge", "arst": arst,
                                            "srst": srst, "data": [], "file": at.file, "line": at.line,
                                            "memory": tgt in self.memories and tgt not in reset_only})
            f["data"].extend(data.get(tgt, []))
            if tgt in reset_only:
                f["memory"] = False     # an array with a reset is registers (Yosys mem2reg)
        return end

    def _cond_pure(self, conds: list[tuple[set[str], int | None, str | None]]) -> tuple[str, bool] | None:
        _ids, idx, branch = conds[0]
        if idx is None or self.text(idx) != "if":
            return None
        p = self.pure(idx + 2, self.m(idx + 1))
        if p and branch == "else":
            return p[0], not p[1]
        return p

    def _record_comb(self, a: dict[str, Any], line: int) -> None:
        cids = set().union(*[c[0] for c in a["conds"]]) if a["conds"] else set()
        pure = a["pure"] if not a["conds"] and not a["idx"] else None
        for tgt in a["targets"]:
            self.comb[tgt].append({"ids": a["rhs"] | a["idx"] | cids, "pure": pure, "line": line})

    def _assignment(self, i: int, p: int, k: int, conds: list) -> dict[str, Any]:
        targets: set[str] = set()
        idx: set[str] = set()
        depth = 0
        x = i
        while x < p:
            t = self.t[x]
            if t.text == "[":
                e = self.m(x)
                idx |= self.ids(x + 1, e)
                x = e + 1
                continue
            if t.text in ("{", "(", "}", ")"):
                depth += 1 if t.text in ("{", "(") else -1
            elif t.kind == "identifier" and t.text not in KEYWORDS and self.text(x - 1) not in (".", "::") \
                    and self.text(x + 1) != "::":
                targets.add(t.text)
                self.signals.add(t.text)
            x += 1
        op = self.text(p)
        a, b = self.fold(p + 1, k)
        rhs = self.ids(a, b)
        pure = self.pure(a, b)
        if op not in ("=", "<="):
            rhs |= targets
            pure = None
        return {"targets": targets, "idx": idx, "rhs": rhs, "pure": pure, "conds": conds,
                "line": self.t[i].line if i < self.n else 0}

    def stmt(self, i: int, conds: list, sink: Callable[[dict[str, Any]], None] | None) -> int:
        """Walk one statement; report assignments to ``sink``; return the index after it."""
        n = self.n
        if i >= n:
            return n
        t = self.text(i)
        if t in ("unique", "unique0", "priority"):
            return self.stmt(i + 1, conds, sink)
        if t == "begin":
            i = self.label(i + 1)
            while i < n and self.text(i) != "end":
                i = self.stmt(i, conds, sink)
            return self.label(i + 1)
        if t == "fork":
            i = self.label(i + 1)
            while i < n and self.text(i) not in ("join", "join_any", "join_none"):
                i = self.stmt(i, conds, sink)
            return self.label(i + 1)
        if t == "if":
            j = self.m(i + 1)
            c = self.ids(i + 2, j)
            k = self.stmt(j + 1, conds + [(c, i, "then")], sink)
            if self.text(k) == "else":
                k = self.stmt(k + 1, conds + [(c, i, "else")], sink)
            return k
        if t in ("case", "casez", "casex", "randcase"):
            j = self.m(i + 1)
            sel = self.ids(i + 2, j)
            k = j + 1
            if self.text(k) in ("inside", "matches"):
                k += 1
            while k < n and self.text(k) != "endcase":
                if self.text(k) == "default":
                    k = k + 2 if self.text(k + 1) == ":" else k + 1
                    lab: set[str] = set()
                else:
                    c = self._colon(k)
                    lab = self.ids(k, c)
                    k = c + 1
                k = self.stmt(k, conds + [(sel | lab, None, None)], sink)
            return k + 1
        if t in ("for", "while", "repeat", "foreach"):
            j = self.m(i + 1)
            return self.stmt(j + 1, conds + [(self.ids(i + 2, j), None, None)], sink)
        if t == "do":
            k = self.stmt(i + 1, conds, sink)
            if self.text(k) == "while":
                k = self.semi(k) + 1
            return k
        if t == "forever":
            return self.stmt(i + 1, conds, sink)
        if t in ("@", "#"):
            k = i + 1
            if self.text(k) == "(":
                k = self.m(k) + 1
            elif self.text(k) == "#":
                k += 2
            else:
                k += 1
            return self.stmt(k, conds, sink)
        if t == "wait":
            return self.stmt(self.m(i + 1) + 1, conds, sink)
        if t == ";":
            return i + 1
        if t in ("assert", "assume", "cover"):
            k = self.m(i + 1) + 1 if self.text(i + 1) == "(" else i + 1
            if self.text(k) in (";",):
                return k + 1
            if self.text(k) == "else":
                return self.stmt(k + 1, conds, None)
            return self.stmt(k, conds, None)
        if t in DECL_KW or t in ("automatic", "static", "const", "var", "type"):
            k = self.semi(i)
            return k + 1
        k = self.semi(i)
        p = next((x for x in range(i, k) if self.text(x) in ASSIGN_OPS and _depth(self, i, x) == 0), None)
        if p is not None:
            if sink is not None:
                sink(self._assignment(i, p, k, conds))
        elif sink is not None and k - i == 2 and self.text(i + 1) in ("++", "--"):
            name = self.text(i)
            if name in self.signals:
                sink({"targets": {name}, "idx": set(), "rhs": {name}, "pure": None, "conds": conds,
                      "line": self.t[i].line})
        return k + 1


def _fold(toks: list[Tok], i: int, j: int, env: dict[str, int],
          ids: Callable[[int, int], set[str]], match: Callable[[int], int]) -> tuple[int, int]:
    from fv_design import const_eval
    for _ in range(16):
        while i < j and toks[i].text == "(" and match(i) == j - 1:
            i += 1
            j -= 1
        depth, q = 0, None
        for k in range(i, j):
            t = toks[k].text
            if t in OPEN:
                depth += 1
            elif t in (")", "]", "}"):
                depth -= 1
            elif t == "?" and depth == 0:
                q = k
                break
        if q is None or ids(i, q):
            return i, j
        depth, nest, c = 0, 0, None
        for k in range(q + 1, j):
            t = toks[k].text
            if t in OPEN:
                depth += 1
            elif t in (")", "]", "}"):
                depth -= 1
            elif depth == 0 and t == "?":
                nest += 1
            elif depth == 0 and t == ":":
                if nest == 0:
                    c = k
                    break
                nest -= 1
        if c is None:
            return i, j
        val = const_eval(" ".join(t.text for t in toks[i:q]), env)
        if val is None:
            return i, j
        i, j = (q + 1, c) if val else (c + 1, j)
    return i, j


def _depth(flow: ModuleFlow, start: int, pos: int) -> int:
    depth = 0
    for k in range(start, pos):
        t = flow.t[k].text
        if t in OPEN:
            depth += 1
        elif t in (")", "]", "}"):
            depth -= 1
    return depth


def _sync_polarity(inner: list[str], inverted: bool) -> str:
    text = " ".join(inner)
    zero = r"(?:'0|1'b0|1'h0|1'd0|0)"
    if re.search(r"==\s*" + zero + r"\b", text) or re.search(r"!=\s*(?:'1|1'b1|1'h1|1'd1|1)\b", text):
        return "low"
    return "low" if inverted else "high"


# -- flattened register graph --------------------------------------------------------------------

_EXPR_TOKEN = re.compile(r"\d+'[sS]?[bBoOdDhH][0-9a-fA-FxXzZ_?]+|'[01xXzZ]|[A-Za-z_][A-Za-z0-9_$]*"
                         r"|\d+|<=|>=|==|!=|\+:|-:|::|&&|\|\||\S")


def _expr_tokens(expr: str) -> list[Tok]:
    out = []
    for m in _EXPR_TOKEN.finditer(expr):
        s = m.group(0)
        kind = "identifier" if re.match(r"^[A-Za-z_]", s) else ("number" if s[0].isdigit() or s[0] == "'" else "symbol")
        out.append(Tok(s, kind, "", 0))
    return out


class _Graph:
    def __init__(self) -> None:
        self.bits: dict[str, int] = {}
        self.cells: dict[str, dict[str, Any]] = {}
        self.next_bit = 2
        self.next_cell = 0

    def bit(self, net: str) -> int:
        if net not in self.bits:
            self.bits[net] = self.next_bit
            self.next_bit += 1
        return self.bits[net]

    def cell(self, ctype: str, conns: dict[str, list[int]], dirs: dict[str, str],
             params: dict[str, Any] | None = None, attrs: dict[str, Any] | None = None) -> str:
        self.next_cell += 1
        name = f"$q3a${self.next_cell}"
        self.cells[name] = {"type": ctype, "connections": conns, "port_directions": dirs,
                            "parameters": params or {}, "attributes": attrs or {}}
        return name

    def logic(self, inputs: list[str], out: str | None = None) -> int:
        """A combinational cell over ``inputs``; returns its output bit."""
        y = self.bit(out) if out else self._anon()
        conns = {f"A{i}": [self.bit(n)] for i, n in enumerate(sorted(set(inputs)))}
        dirs = {k: "input" for k in conns}
        conns["Y"] = [y]
        dirs["Y"] = "output"
        self.cell("$q3a_logic" if inputs else "$q3a_const", conns, dirs)
        return y

    def copy(self, src: str, inverted: bool, out: str | None = None) -> int:
        y = self.bit(out) if out else self._anon()
        self.cell("$not" if inverted else "$buf", {"A": [self.bit(src)], "Y": [y]},
                  {"A": "input", "Y": "output"})
        return y

    def _anon(self) -> int:
        b = self.next_bit
        self.next_bit += 1
        return b


def _net(scope: str, name: str) -> str:
    return f"{scope}.{name}" if scope else name


def netlist(manifest: dict[str, Any], cross_check: bool | None = None) -> dict[str, Any]:
    """Flattened register graph of the top, in the Yosys-JSON shape ``fv_domains`` reads."""
    stage = Stage(manifest)
    top = stage.top
    params = manifest.get("parameters") or None
    etop = elaborate(stage, top, params)
    mtoks = module_tokens(stage.tokens())
    flows: dict[str, ModuleFlow] = {}
    notes: list[str] = []

    def flow_for(module: str, elab: dict[str, Any], port_names: set[str]) -> ModuleFlow | None:
        if module in stage.stubs or module not in mtoks:
            return None
        key = json.dumps([module, sorted(elab.get("parameters", {}).items())], default=str)
        if key in flows:
            return flows[key]
        own = elab
        if module != top:
            try:
                own = elaborate(stage, module, {k: v for k, v in elab.get("parameters", {}).items()})
            except FvError as exc:
                notes.append(f"module {module} could not be elaborated alone ({str(exc).splitlines()[-1]}); "
                             "generate branches were not filtered")
                own = {"parameters": elab.get("parameters", {}), "localparams": elab.get("localparams", {}),
                       "signals": {}, "generate": [], "ports": elab.get("ports", [])}
        env = {k: v for k, v in {**own.get("parameters", {}), **own.get("localparams", {})}.items()
               if isinstance(v, int)}
        gen_decls = {g["path"].split(".")[-1] for g in own.get("generate", []) if g["kind"] == "declaration"}
        signals = set(port_names) | set(own.get("signals", {})) | gen_decls
        pnames = set(own.get("parameters", {})) | set(own.get("localparams", {}))
        fl = ModuleFlow(mtoks[module], signals, own.get("generate", []), env, pnames)
        for name, w in own.get("signals", {}).items():
            fl.widths[name] = w
        for p in own.get("ports", []):
            fl.widths[p["name"]] = p["width"]
        flows[key] = fl
        return fl

    scopes: list[tuple[str, str, ModuleFlow | None]] = [
        ("", top, flow_for(top, etop, {p["name"] for p in etop["ports"]}))]
    for inst in etop["instances"]:
        scopes.append((inst["path"], inst["module"],
                       flow_for(inst["module"], inst, {p["name"] for p in inst["ports"]})))
    inst_paths = {i["path"] for i in etop["instances"]}

    g = _Graph()
    widths: dict[str, int] = {}
    flops: dict[str, dict[str, Any]] = {}
    sources: dict[str, list[tuple[set[str], tuple[str, bool] | None]]] = defaultdict(list)
    for scope, module, fl in scopes:
        if fl is None:
            continue
        for name, w in fl.widths.items():
            widths.setdefault(_net(scope, name), w)
        for name, f in fl.flops.items():
            flops[_net(scope, name)] = {**f, "scope": scope}
        for name, recs in fl.comb.items():
            for r in recs:
                pure = (_net(scope, r["pure"][0]), r["pure"][1]) if r["pure"] else None
                sources[_net(scope, name)].append(({_net(scope, x) for x in r["ids"]}, pure))
    # Instance connections: child port <- parent expression (inputs), parent <- child (outputs).
    parent_flow = {scope: fl for scope, _m, fl in scopes}
    for inst in etop["instances"]:
        parent = _parent(inst["path"], inst_paths)
        pfl = parent_flow.get(parent)
        for c in inst["connections"]:
            toks = _expr_tokens(c["expr"])
            if pfl is not None:
                pm = {}
                st: list[int] = []
                for k2, t2 in enumerate(toks):
                    if t2.text in OPEN:
                        st.append(k2)
                    elif t2.text in (")", "]", "}") and st:
                        pm[st.pop()] = k2
                fa, fb = _fold(toks, 0, len(toks), pfl.env,
                               lambda a, b, _t=toks, _s=pfl.signals: {x.text for x in _t[a:b]
                                                                      if x.kind == "identifier" and x.text in _s},
                               lambda k3, _pm=pm: _pm.get(k3, k3))
                toks = toks[fa:fb]
            child = _net(inst["path"], c["port"])
            widths.setdefault(child, c["width"])
            psigs = pfl.signals if pfl else set()
            ids = {t.text for t in toks if t.kind == "identifier" and t.text in psigs}
            if pfl is None:
                ids = {t.text for t in toks if t.kind == "identifier" and t.text not in KEYWORDS}
            pure = _pure_expr(toks, psigs if pfl else ids)
            if c["direction"] == "output":
                for name in _concat_targets(toks, ids):
                    sources[_net(parent, name)].append(({child}, (child, False)))
            else:
                sources[child].append(({_net(parent, x) for x in ids},
                                       (_net(parent, pure[0]), pure[1]) if pure else None))

    for p in etop["ports"]:
        g.bit(p["name"])
        widths.setdefault(p["name"], p["width"])
    flops, removed = _live(flops, sources, {p["name"] for p in etop["ports"] if p["direction"] != "input"})
    if removed:
        notes.append(f"{removed} register(s) drive no output and were dropped (as Yosys opt_clean does)")
    # Combinational drivers.
    for net, srcs in sources.items():
        if net in flops:
            continue
        if len(srcs) == 1 and srcs[0][1] is not None:
            g.copy(srcs[0][1][0], srcs[0][1][1], out=net)
        else:
            g.logic([x for s in srcs for x in s[0]], out=net)
    # Registers.
    for net, f in flops.items():
        scope = f["scope"]
        conns: dict[str, list[int]] = {"CLK": [g.bit(_net(scope, f["clock"]))], "Q": [g.bit(net)]}
        params_: dict[str, Any] = {"CLK_POLARITY": 0 if f["edge"] == "negedge" else 1}
        data = f["data"]
        en: int | None = None
        if len(data) == 1 and data[0]["pure"] and not data[0]["idx"]:
            src, inv = data[0]["pure"]
            conns["D"] = [g.bit(_net(scope, src)) if not inv else g.copy(_net(scope, src), True)]
            if data[0]["cond"]:
                cp = data[0]["cond_pure"]
                en = g.copy(_net(scope, cp[0]), cp[1]) if cp else \
                    g.logic([_net(scope, x) for x in data[0]["cond"]])
        elif data:
            ins = set()
            for d in data:
                ins |= d["rhs"] | d["idx"] | d["cond"]
            conns["D"] = [g.logic([_net(scope, x) for x in ins])]
        else:
            conns["D"] = [g.logic([])]
        base = "$dff"
        if f["arst"]:
            base = "$adff"
            conns["ARST"] = [g.bit(_net(scope, f["arst"][0][0]))]
            params_["ARST_POLARITY"] = 1 if f["arst"][0][1] == "high" else 0
        elif f["srst"]:
            base = "$sdff"
            conns["SRST"] = [g.bit(_net(scope, f["srst"][0]))]
            params_["SRST_POLARITY"] = 1 if f["srst"][1] == "high" else 0
        if en is not None:
            conns["EN"] = [en]
            params_["EN_POLARITY"] = 1
            base += "e"
        attrs = {"src": stage.where(f["file"], f["line"]), "q3a_width": widths.get(net, 1)}
        if f.get("memory"):
            # Memories end the fan-in cone (fv_domains MEM_TYPES), as Yosys $mem cells do.
            mconns = {"RD_DATA": conns["Q"], "WR_CLK": conns["CLK"], "WR_DATA": conns["D"]}
            if "EN" in conns:
                mconns["WR_EN"] = conns["EN"]
            g.cell("$mem_v2", mconns, {k: ("output" if k == "RD_DATA" else "input") for k in mconns},
                   {}, attrs)
            continue
        dirs = {k: ("output" if k == "Q" else "input") for k in conns}
        g.cell(base, conns, dirs, params_, attrs)

    ports = {p["name"]: {"direction": p["direction"], "bits": [g.bit(p["name"])]} for p in etop["ports"]}
    netnames = {net: {"bits": [b], "hide_name": 0} for net, b in g.bits.items()}
    mod: dict[str, Any] = {"ports": ports, "cells": g.cells, "netnames": netnames,
                           "attributes": {"frontend": "q3aformal",
                                          "q3a_blackboxes": sorted(stage.stubs),
                                          "q3a_notes": notes,
                                          "q3a_pruned_sources": [str(p) for p in stage.pruned]}}
    if cross_check is None:
        cross_check = _cross_check_enabled(manifest)
    if cross_check:
        mod["attributes"]["q3a_cross_check"] = event_cross_check(stage, etop, flops, sources)
    return mod


def _live(flops: dict[str, dict[str, Any]], sources: dict[str, list],
          outputs: set[str]) -> tuple[dict[str, dict[str, Any]], int]:
    """Keep the registers in the fan-in of a top-level output (Yosys opt_clean)."""
    def inputs_of(net: str) -> set[str]:
        if net in flops:
            f = flops[net]
            sc = f["scope"]
            out = {_net(sc, f["clock"])}
            out |= {_net(sc, a) for a, _ in f["arst"]}
            if f["srst"]:
                out.add(_net(sc, f["srst"][0]))
            for d in f["data"]:
                out |= {_net(sc, x) for x in d["rhs"] | d["idx"] | d["cond"]}
            return out
        return {x for s in sources.get(net, []) for x in s[0]}
    live: set[str] = set()
    todo = list(outputs)
    while todo:
        net = todo.pop()
        if net in live:
            continue
        live.add(net)
        todo.extend(inputs_of(net) - live)
    kept = {n: f for n, f in flops.items() if n in live}
    return kept, len(flops) - len(kept)


def _pure_expr(toks: list[Tok], signals: set[str]) -> tuple[str, bool] | None:
    i, j, inv = 0, len(toks), False
    while i < j and toks[i].text in ("~", "!"):
        inv = not inv
        i += 1
    if i < j and toks[i].kind == "identifier" and toks[i].text in signals:
        name = toks[i].text
        k = i + 1
        while k < j and toks[k].text == "[":
            e = _match_from(toks, k)
            if any(t.kind == "identifier" and t.text in signals for t in toks[k + 1:e]):
                return None
            k = e + 1
        if k == j:
            return name, inv
    return None


def _concat_targets(toks: list[Tok], ids: set[str]) -> list[str]:
    """Parent signals written by an output connection (outside index brackets)."""
    out, depth = [], 0
    for t in toks:
        if t.text == "[":
            depth += 1
        elif t.text == "]":
            depth -= 1
        elif depth == 0 and t.kind == "identifier" and t.text in ids:
            out.append(t.text)
    return out


def _cross_check_enabled(manifest: dict[str, Any]) -> bool:
    try:
        from fv_tools import frontend_config
        return bool(frontend_config(manifest).get("frontend_cross_check", True))
    except Exception:
        return True


def _resolve_clock(net: str, sources: dict[str, list], inputs: set[str]) -> str | None:
    seen = set()
    while net not in inputs and net not in seen:
        seen.add(net)
        srcs = sources.get(net) or []
        if len(srcs) != 1 or srcs[0][1] is None:
            return None
        net = srcs[0][1][0]
    return net if net in inputs else None


def event_cross_check(stage: Stage, etop: dict[str, Any], flops: dict[str, dict[str, Any]],
                      sources: dict[str, list], timeout_s: int = 120) -> dict[str, Any]:
    """Compare register clocks/async resets with Q3AFORMAL's own event schedule."""
    inputs = {p["name"] for p in etop["ports"] if p["direction"] == "input"}
    clock_of: dict[str, str] = {}
    reset_of: dict[str, str] = {}
    for net, f in flops.items():
        c = _resolve_clock(_net(f["scope"], f["clock"]), sources, inputs)
        if c:
            clock_of[net] = c
        if f["arst"]:
            r = _resolve_clock(_net(f["scope"], f["arst"][0][0]), sources, inputs)
            if r:
                reset_of[net] = r
    if not clock_of:
        return {"status": "SKIPPED", "reason": "no register clocked by a top-level input"}
    probe_clock = sorted(set(clock_of.values()))[0]
    decl, conns, wires = [], [], []
    for p in etop["ports"]:
        rng = f"[{p['width'] - 1}:0] " if p["width"] > 1 else ""
        if p["direction"] == "input":
            decl.append(f"input logic {rng}{p['name']}")
        else:
            wires.append(f"  logic {rng}{p['name']};")
        conns.append(f".{p['name']}({p['name']})")
    params = ", ".join(f".{k}({v})" for k, v in etop["parameters"].items() if isinstance(v, int))
    text = (f"module fv_frontend_probe({', '.join(decl)});\n" + "\n".join(wires) + "\n"
            f"  {stage.top} {'#(' + params + ') ' if params else ''}u_dut({', '.join(conns)});\n"
            f"  fv_frontend_probe_cover: cover property (@(posedge {probe_clock}) 1'b1);\n"
            "endmodule\n")
    (stage.root / PROBE_FILE).write_text(text, encoding="utf-8")
    man = stage.write_manifest("probe", "fv_frontend_probe", None, PROFILE_EVENT, [PROBE_FILE])
    out = stage.root / "probe_out"
    if out.exists():
        shutil.rmtree(out)
    res = stage.run(["dev-check-events", str(man), "--property", "fv_frontend_probe_cover",
                     "--output-dir", str(out), "--frames", "1"], timeout_s=timeout_s)
    sched = out / "witness.schedule"
    if res["timed_out"]:
        return {"status": "SKIPPED", "reason": f"event schedule timed out after {timeout_s}s"}
    if not sched.is_file():
        return {"status": "SKIPPED", "reason": "Q3AFORMAL could not lower the design with the "
                "event-mask profile: " + _error(res).splitlines()[0][:300]}
    st_clock: dict[str, str] = {}
    st_reset: dict[str, str] = {}
    for line in sched.read_text(encoding="utf-8", errors="replace").splitlines():
        # States of the top module are named through the probe's port wires.
        # Registers that drive an output port are named `__state_output.<port>`.
        m = re.match(r'^state "(?:u_dut\.)?(?:__state_output\.)?([^"]+)" "([^"]+)"', line)
        if m and not m[1].startswith("__q3a"):
            st_clock[m[1]] = m[2]
        m = re.match(r'^reset "(?:u_dut\.)?(?:__state_output\.)?([^"]+)" "([^"]+)" (\w+)', line)
        if m:
            st_reset[m[1]] = m[2]
    common = sorted(set(st_clock) & set(clock_of))
    mism = [f"{n}: dataflow clock {clock_of[n]}, Q3AFORMAL clock {st_clock[n]}"
            for n in common if clock_of[n] != st_clock[n]]
    mism += [f"{n}: dataflow async reset {reset_of.get(n) or '-'}, Q3AFORMAL async reset {st_reset.get(n) or '-'}"
             for n in common if (reset_of.get(n) or None) != (st_reset.get(n) or None)
             and (n in reset_of or n in st_reset)]
    only_q3a = sorted(n for n in st_clock if n not in flops)
    status = "DISAGREES" if mism else ("AGREES" if common else "NOT_COMPARED")
    return {"status": status, "checked": len(common),
            "schedule_states": len(st_clock), "mismatches": mism[:50],
            "registers_not_in_dataflow": only_q3a[:50]}
