"""Minimal waveform evidence for formal SVA runs.

Generates:
- per-property .vcd (always present; real trace if available, else synthetic)
- per-property .gtkw and .signals.json for quick waveform debugging

This is intentionally dependency-light and stdlib-only.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from fv_common import project_root, read_json, rel_to, run_cmd, sanitize, write_text


def _parse_vcd(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    vars_: list[dict[str, Any]] = []
    id2 = {}
    t = 0
    scope = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if line.startswith("$scope"):
            parts = line.split()
            scope.append(parts[2] if len(parts) > 2 else "")
        elif line.startswith("$upscope"):
            if scope:
                scope.pop()
        elif line.startswith("$var"):
            parts = line.split()
            if len(parts) >= 5:
                width = int(parts[2])
                vid = parts[3]
                name = parts[4]
                full = ".".join([s for s in scope if s] + [name])
                rec = {"id": vid, "name": full, "width": width, "samples": []}
                vars_.append(rec)
                id2[vid] = rec
        elif line.startswith("$dumpvars") or line.startswith("$enddefinitions"):
            pass
        elif line.startswith("#"):
            try:
                t = int(line[1:])
            except Exception:
                pass
        elif line[0] in "bBrR":
            # Vector value "b0101 <id>" (checked before scalars: 'b' is not a
            # scalar value character).
            parts = line.split()
            if len(parts) == 2:
                val = parts[0][1:]
                vid = parts[1]
                if vid in id2:
                    id2[vid]["samples"].append((t, val))
        elif line[0] in "01xzXZ" and len(line) >= 2:
            val = line[0]
            vid = line[1:].strip()
            if vid in id2:
                id2[vid]["samples"].append((t, val))
        i += 1
    # normalize to per-signal timeline
    max_t = 0
    for v in vars_:
        if v["samples"]:
            max_t = max(max_t, max(tt for tt, _ in v["samples"]))
    for v in vars_:
        samp = sorted(v["samples"], key=lambda x: x[0])
        # forward fill
        out = []
        cur = "x" if v["width"] == 1 else "x"
        si = 0
        for tt in range(max_t + 1):
            while si < len(samp) and samp[si][0] <= tt:
                cur = samp[si][1]
                si += 1
            out.append(cur)
        v["timeline"] = out
    return {"max_t": max_t, "vars": vars_}


def _fmt_val(v: str, width: int) -> str:
    v = str(v)
    if width <= 1 or any(c in v.lower() for c in "xz"):
        return v
    try:
        return "%X" % int(v, 2)
    except ValueError:
        return v


def cycle_table(vcd: dict[str, Any], signals: list[str], clock: str | None,
                max_cycles: int = 12, max_signals: int = 10) -> dict[str, Any]:
    """Values of the signals of interest sampled at each rising edge of the property's
    clock (the value just before the edge, as SVA samples it), for the last cycles of
    the trace. Signals are de-duplicated by their short name (DUT port vs harness copy)."""
    vars_ = vcd.get("vars") or []
    short = lambda n: str(n).split(".")[-1]
    clk = None
    if clock:
        cands = [v for v in vars_ if short(v["name"]) == short(clock) and v["width"] == 1]
        clk = min(cands, key=lambda v: v["name"].count(".")) if cands else None
    tl_len = int(vcd.get("max_t") or 0) + 1
    if clk:
        tl = clk["timeline"]
        edges = [t for t in range(1, len(tl)) if tl[t - 1] == "0" and tl[t] == "1"]
        samples = [max(0, t - 1) for t in edges]
    else:
        samples = list(range(tl_len))
    samples = samples[-max_cycles:]
    picked: dict[str, dict[str, Any]] = {}
    for name in signals:
        cands = [v for v in vars_ if v["name"] == name or short(v["name"]) == short(name)]
        if not cands:
            continue
        v = min(cands, key=lambda x: x["name"].count("."))
        key = short(v["name"])
        if key in picked or (clk is not None and key == short(clk["name"])):
            continue
        picked[key] = v
        if len(picked) >= max_signals:
            break
    first = len(edges) - len(samples) if clk else 0
    return {"clock": short(clk["name"]) if clk else None,
            "cycles": [first + i + 1 for i in range(len(samples))] if clk else samples,
            "rows": [{"signal": k, "values": [_fmt_val(v["timeline"][t] if t < len(v["timeline"]) else "?",
                                                       v["width"]) for t in samples]}
                     for k, v in picked.items()]}


# SVG snapshots were removed; VCD + GTKW are the waveform evidence/debug artifacts.


SYNTHETIC_COMMENT = "SYNTHETIC - NOT A VERIFICATION TRACE"


def _port_widths(manifest: dict[str, Any] | None,
                 contract: dict[str, Any] | None = None) -> dict[str, int]:
    widths: dict[str, int] = {}
    sources: list[Any] = []
    if manifest:
        ipath = Path((manifest.get("_paths") or {}).get("interface", "") or "")
        if str(ipath) and ipath.is_file():
            try:
                sources.append(read_json(ipath).get("ports") or [])
            except Exception:
                pass
    sources.append(((contract or {}).get("interface") or {}).get("ports") or [])
    for ports in sources:
        for port in ports:
            if not isinstance(port, dict) or not port.get("name"):
                continue
            try:
                widths.setdefault(str(port["name"]), max(1, int(port.get("width") or 1)))
            except (TypeError, ValueError):
                widths.setdefault(str(port["name"]), 1)
    return widths


def _synthetic_vcd(pid: str, status: str, prop: dict[str, Any],
                   manifest: dict[str, Any] | None = None,
                   contract: dict[str, Any] | None = None) -> str:
    """Illustrative no-trace VCD using real RTL port names when available.

    It is clearly marked inside the file (``$comment``) and the scope is named
    ``synthetic`` so it cannot be mistaken for solver evidence.
    """
    rtl_ports = _rtl_port_names(manifest, contract) if manifest else []
    rtl_set = set(rtl_ports)
    widths = _port_widths(manifest, contract)
    design = (contract or {}).get("design") or (manifest or {}).get("design") or {}
    clk = str(prop.get("clock_signal") or (design.get("clock") or {}).get("signal") or "clk").strip() or "clk"
    rst = str(prop.get("reset_signal") or (design.get("reset") or {}).get("signal") or "rst_n").strip() or "rst_n"

    wanted = []
    for n in [clk, rst] + _expr_signals(prop):
        if not n:
            continue
        if rtl_set and n not in rtl_set:
            continue
        if n not in wanted:
            wanted.append(n)
    if not wanted:
        wanted = [clk, rst]
    wanted = wanted[:12]

    # VCD id chars
    id_chars = [chr(c) for c in range(33, 127) if chr(c) not in "#$"]
    lines = [
        f"$comment {SYNTHETIC_COMMENT} $end",
        f"$comment property {pid} status {status}: no backend trace exists; "
        "values are illustrative only $end",
        "$timescale 1ns $end",
        "$scope module synthetic $end",
    ]
    var_ids: dict[str, str] = {}
    var_w: dict[str, int] = {}
    for i, name in enumerate(wanted):
        vid = id_chars[i] if i < len(id_chars) else f"id{i}"
        var_ids[name] = vid
        width = 1 if name in (clk, rst) else widths.get(name, 1)
        var_w[name] = width
        rng = f" [{width - 1}:0]" if width > 1 else ""
        lines.append(f"$var wire {width} {vid} {name}{rng} $end")
    lines.extend(["$upscope $end", "$enddefinitions $end", "#0"])

    def value(name: str, bit: str) -> str:
        if var_w[name] > 1:
            return f"b{bit * var_w[name] if bit == '0' else '1'} {var_ids[name]}"
        return f"{bit}{var_ids[name]}"

    for name in var_ids:
        lines.append(value(name, "0"))
    for t in range(1, 11):
        lines.append(f"#{t}")
        if clk in var_ids:
            lines.append(value(clk, "1" if t % 2 == 1 else "0"))
        if rst in var_ids:
            lines.append(value(rst, "1" if t >= 5 else "0"))
        for name in var_ids:
            if name in (clk, rst):
                continue
            # simple illustrative toggle after reset
            lines.append(value(name, "1" if t >= 6 else "0"))
    return "\n".join(lines) + "\n"


def _norm_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _id_dirnames(prop: dict[str, Any]) -> set[str]:
    """Exact directory names a backend uses for this property (no substrings)."""
    pid = str(prop.get("id") or "")
    names = {pid, pid.lower()}
    if pid:
        names.add(sanitize(pid).lower())
    if prop.get("file_san"):
        names.add(str(prop["file_san"]))
    names.discard("")
    return names


_BACKEND_DIRS = {"yosys": "sat", "sat": "sat", "symbiyosys": "sby", "sby": "sby",
                 "q3aformal": "q3aformal"}


def _backend_dirs(prop: dict[str, Any]) -> list[str]:
    """Build sub-directories of the backend that produced this result.

    A trace left by a different backend is not evidence for this result.
    Without backend information every known directory is searched.
    """
    config = prop.get("config") if isinstance(prop.get("config"), dict) else {}
    for key in (config.get("backend_kind"), prop.get("backend_kind"),
                config.get("backend"), prop.get("backend")):
        d = _BACKEND_DIRS.get(str(key or "").lower())
        if d:
            return [d]
    return ["sat", "sby", "q3aformal"]


def _trace_candidates(prop: dict[str, Any], root: Path, build: Path) -> list[Path]:
    """Trace files that belong to exactly this property's current run.

    Backends clear their per-property output directories before each run, so
    any trace found here was produced by the run recorded in the results.
    Directories are matched by exact name, never by substring, and report log
    directories are never scanned (they are shared by all properties).
    """
    found: list[Path] = []

    def add(path: Path) -> None:
        path = path if path.is_absolute() else root / path
        if path.is_file() and path not in found:
            found.append(path)

    if prop.get("trace_vcd"):
        add(Path(str(prop["trace_vcd"])))
    for row in prop.get("counterexample") or []:
        text = str(row).strip()
        match = re.search(r"trace_(?:vcd|fst):\s*(.+)$", text)
        if match:
            add(Path(match.group(1).strip()))
        elif re.search(r"\.(?:vcd|fst)$", text, re.I):
            add(Path(text))
    names = _id_dirnames(prop)
    for backend_dir in _backend_dirs(prop):
        base = build / backend_dir
        if not base.is_dir():
            continue
        for name in sorted(names):
            directory = base / name
            if not directory.is_dir():
                continue
            if backend_dir == "q3aformal":
                add(directory / "trace.vcd")
                add(directory / "trace.fst")
            for ext in ("*.vcd", "*.fst"):
                for path in sorted(directory.rglob(ext)):
                    add(path)
    # Explicitly named traces (result field / counterexample rows) come first;
    # directory hits follow, VCD before FST.
    explicit = [p for p in found if p in set(explicit_named(prop, root))]
    rest = sorted((p for p in found if p not in explicit),
                  key=lambda p: (p.suffix.lower() != ".vcd", str(p)))
    return explicit + rest


def explicit_named(prop: dict[str, Any], root: Path) -> list[Path]:
    out: list[Path] = []
    raw = [str(prop.get("trace_vcd") or "")]
    for row in prop.get("counterexample") or []:
        m = re.search(r"trace_(?:vcd|fst):\s*(.+)$", str(row).strip())
        if m:
            raw.append(m.group(1).strip())
    for r in raw:
        if r:
            path = Path(r)
            out.append(path if path.is_absolute() else root / path)
    return out


def _materialize_vcd(candidate: Path, out_vcd: Path) -> tuple[str, str]:
    suffix = candidate.suffix.lower()
    if suffix == ".vcd":
        out_vcd.write_bytes(candidate.read_bytes())
        return "trace", ""
    if suffix == ".fst":
        exe = shutil.which("fst2vcd")
        if exe:
            res = run_cmd([exe, "-o", str(out_vcd), str(candidate)],
                          cwd=candidate.parent, timeout_s=60)
            if res.get("returncode") == 0 and out_vcd.is_file() and out_vcd.stat().st_size:
                return "fst_converted", ""
            if out_vcd.exists():
                out_vcd.unlink()
        return "fst_unconverted", (
            "Found an FST trace but fst2vcd is not available; a synthetic VCD was "
            "written so the evidence still has both files.")
    return "unsupported_trace", f"unsupported trace format {candidate.suffix!r}"


def _expr_signals(prop: dict[str, Any]) -> list[str]:
    try:
        from fv_contract import expr_identifiers
    except Exception:
        expr_identifiers = None
    names: list[str] = []
    for key in ("expr", "trigger", "response", "when", "signal"):
        val = prop.get(key)
        if not isinstance(val, str) or not val.strip():
            continue
        if expr_identifiers:
            try:
                names.extend(expr_identifiers(val))
            except Exception:
                names.extend(re.findall(r"\b[A-Za-z_][A-Za-z0-9_$]*\b", val))
        else:
            names.extend(re.findall(r"\b[A-Za-z_][A-Za-z0-9_$]*\b", val))
    seen = set()
    out = []
    for n in names:
        if n in seen or n in {"prev", "rose", "fell", "stable", "past"}:
            continue
        seen.add(n)
        out.append(n)
    return out


def _rtl_port_names(manifest: dict[str, Any], contract: dict[str, Any] | None = None) -> list[str]:
    """Real top-level RTL ports/pins from interface/contract, in stable order."""
    names: list[str] = []
    seen: set[str] = set()

    def add(name: Any) -> None:
        n = str(name or "").strip()
        if not n or n in seen:
            return
        seen.add(n)
        names.append(n)

    # Prefer design interface (authoritative RTL port list).
    ipath = Path(manifest["_paths"].get("interface", ""))
    if ipath.is_file():
        try:
            iface = read_json(ipath)
            for p in iface.get("ports") or []:
                add(p.get("name"))
        except Exception:
            pass

    if contract is None:
        cpath = Path(manifest["_paths"].get("contract", ""))
        if cpath.is_file():
            try:
                contract = read_json(cpath)
            except Exception:
                contract = None

    design = (contract or {}).get("design") or manifest.get("design") or {}
    # Clock/reset are real RTL pins; include them early.
    for k in ("clock", "reset"):
        obj = design.get(k) or {}
        add(obj.get("signal"))
    for arr in ("clocks", "resets"):
        for obj in design.get(arr) or []:
            if isinstance(obj, dict):
                add(obj.get("signal"))

    # Contract interface fallback.
    for p in ((contract or {}).get("interface") or {}).get("ports") or []:
        add(p.get("name"))
    return names


def _vcd_var_names(vcd: dict[str, Any]) -> list[str]:
    return [str(v.get("name") or "") for v in (vcd.get("vars") or []) if v.get("name")]


def _is_formal_internal(name: str) -> bool:
    n = name.lower()
    base = n.rsplit(".", 1)[-1]
    if base.startswith(("anyinit", "anyseq", "smt_", "_smt_", "formal_", "fv_")):
        return True
    if "fv_start" in base or "fv_cycle" in base or "fv_cover" in base:
        return True
    return False


def _pick_relevant_vcd_signals(prop: dict[str, Any], vcd: dict[str, Any],
                               manifest: dict[str, Any] | None = None,
                               contract: dict[str, Any] | None = None,
                               limit: int = 24) -> list[str]:
    """Pick real RTL-related signals from VCD for debug.

    Preference order: property expr signals that map to RTL ports, clock/reset
    ports, other RTL ports referenced by property, then remaining related RTL
    ports. Formal-internal signals are excluded from GTKW debug view.
    """
    rtl_ports = _rtl_port_names(manifest, contract) if manifest else []
    wanted = _expr_signals(prop)

    # Keep only wanted names that look like real RTL ports when we know ports.
    rtl_set = set(rtl_ports)
    wanted_ports = [w for w in wanted if w in rtl_set] if rtl_set else wanted[:]

    # Add clock/reset/domain pins relevant to the property.
    design = (contract or {}).get("design") or (manifest or {}).get("design") or {}
    clk = str(prop.get("clock") or (design.get("clock") or {}).get("signal") or "").strip()
    rst = str(prop.get("reset") or (design.get("reset") or {}).get("signal") or "").strip()
    for n in (clk, rst):
        if n and n in rtl_set and n not in wanted_ports:
            wanted_ports.insert(0, n)
        elif n and not rtl_set and n not in wanted_ports:
            wanted_ports.insert(0, n)

    # Ensure we include property-referenced RTL ports not in wanted order.
    for w in wanted:
        if w in rtl_set and w not in wanted_ports:
            wanted_ports.append(w)

    vnames = _vcd_var_names(vcd)
    if not vnames:
        return wanted_ports[:limit] or wanted[:limit]

    def norm(x: str) -> str:
        return re.sub(r"[^a-z0-9_$.\\[\\]]", "", x.lower())

    selected: list[str] = []
    seen: set[str] = set()

    def add(name: str) -> None:
        if not name or name in seen:
            return
        seen.add(name)
        selected.append(name)

    def best_matches(port: str) -> list[str]:
        pn = norm(port)
        exact = [vn for vn in vnames if norm(vn).rsplit(".", 1)[-1] == pn or norm(vn) == pn]
        if exact:
            return exact
        # Prefer DUT/top-like scopes over monitor internals.
        suf = [vn for vn in vnames if norm(vn).endswith("." + pn) or norm(vn).endswith(pn)]
        suf.sort(key=lambda vn: (int(_is_formal_internal(vn)), len(vn)))
        return suf

    # 1) Property-related real RTL ports.
    for port in wanted_ports:
        for vn in best_matches(port)[:2]:
            if _is_formal_internal(vn):
                continue
            add(vn)
            if len(selected) >= limit:
                return selected[:limit]

    # 2) Other real RTL ports (helps context), prefer non-internal matches.
    for port in rtl_ports:
        if len(selected) >= limit:
            break
        for vn in best_matches(port)[:1]:
            if _is_formal_internal(vn):
                continue
            add(vn)
            break

    # 3) Fallback: any non-internal VCD signal.
    if not selected:
        for vn in vnames:
            if _is_formal_internal(vn):
                continue
            add(vn)
            if len(selected) >= limit:
                break

    return selected[:limit]


def _write_gtkw(path: Path, vcd_path: Path, title: str, signals: list[str], vcd: dict[str, Any] | None = None) -> None:
    width_by_name = {str(v.get("name")): int(v.get("width") or 1) for v in (vcd or {}).get("vars") or []}
    lines = [
        "[*] formal-sva waveform",
        f'[dumpfile] "{vcd_path.name}"',
        f'[savefile] "{path.name}"',
        "[timestart] 0",
        "[size] 1600 900",
        "@200",
        f"-{title}",
    ]
    for sig in signals:
        w = width_by_name.get(sig, 1)
        if w <= 1:
            lines.append("@28")
        else:
            lines.append("@22")
        lines.append(sig)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _counterexample_summary(vcd: dict[str, Any], signals: list[str], max_steps: int = 8) -> dict[str, Any]:
    vars_by_name = {str(v.get("name")): v for v in (vcd.get("vars") or [])}
    max_t = int(vcd.get("max_t", 0))
    if max_t < 0:
        max_t = 0
    # Pick last steps; CEXs are usually near the end.
    start = max(0, max_t - max_steps + 1)
    steps = list(range(start, max_t + 1))
    rows = []
    for name in signals[:16]:
        v = vars_by_name.get(name)
        if not v:
            # try suffix match
            for vn, vv in vars_by_name.items():
                if vn.endswith(name) or name.endswith(vn):
                    v = vv
                    name = vn
                    break
        if not v:
            continue
        tl = v.get("timeline") or []
        vals = [str(tl[t]) if t < len(tl) else "?" for t in steps]
        rows.append({"signal": name, "values": vals})
    return {"times": steps, "rows": rows}


def _wants_waveform(prop: dict[str, Any]) -> str | None:
    """Concise policy: which properties get a waveform, and as what."""
    status = str(prop.get("status") or "")
    if status == "FAIL":
        return "counterexample"
    if status == "COVERED" and prop.get("role") == "cover" and not prop.get("auto"):
        return "cover_witness"
    return None


def _generate_concise(manifest: dict[str, Any], results: dict[str, Any], root: Path,
                      build: Path, wave_dir: Path) -> dict[str, Any]:
    """Real solver traces only: counterexamples and explicit cover witnesses.

    No synthetic VCD, no per-property signal file (the signals of interest go into
    results.json), no index file (results.json is the index).  Stale waveforms of
    this target's properties are removed so the folder never shows an old trace.
    """
    contract = None
    cpath = Path(manifest["_paths"].get("contract", ""))
    if cpath.is_file():
        try:
            contract = read_json(cpath)
        except Exception:
            contract = None
    artifacts = []
    for prop in results.get("properties") or []:
        pid = str(prop.get("id", "?"))
        for ext in (".vcd", ".gtkw", ".signals.json"):
            stale = wave_dir / f"{pid}{ext}"
            if stale.exists():
                stale.unlink()
        trace_kind = _wants_waveform(prop)
        if not trace_kind:
            continue
        cands = [c for c in _trace_candidates(prop, root, build) if c.is_file()]
        entry: dict[str, Any] = {"property": pid, "status": prop.get("status"),
                                 "kind": prop.get("kind"), "role": prop.get("role")}
        if not cands:
            entry["note"] = "backend produced no trace file"
            artifacts.append(entry)
            continue
        wave_dir.mkdir(parents=True, exist_ok=True)
        out_vcd = wave_dir / f"{pid}.vcd"
        out_gtkw = wave_dir / f"{pid}.gtkw"
        try:
            kind, note = _materialize_vcd(cands[0], out_vcd)
            if kind not in ("trace", "fst_converted"):
                out_vcd.unlink(missing_ok=True)
                entry["note"] = note or "trace could not be converted to VCD"
                artifacts.append(entry)
                continue
            vcd = _parse_vcd(out_vcd)
            signals = _pick_relevant_vcd_signals(prop, vcd, manifest, contract)
            _write_gtkw(out_gtkw, out_vcd, f"{pid} {prop.get('status')}", signals, vcd)
            clk = prop.get("clock")
            clk = (clk or {}).get("signal") if isinstance(clk, dict) else clk
            entry.update({"vcd": rel_to(root, out_vcd), "gtkw": rel_to(root, out_gtkw),
                          "vcd_source": rel_to(root, cands[0]), "vcd_kind": kind,
                          "trace_kind": trace_kind, "evidence_class": "verification_trace",
                          "signals_of_interest": signals,
                          "cycle_table": cycle_table(vcd, signals, clk or (manifest.get("clock") or {}).get("signal"))})
        except Exception as exc:  # noqa: BLE001
            entry["error"] = str(exc)
        artifacts.append(entry)
    return {"schema_version": "1.0", "generated": sum(1 for a in artifacts if a.get("vcd")),
            "artifacts": artifacts}


def generate_for_results(manifest: dict[str, Any], results: dict[str, Any] | None = None) -> dict[str, Any]:
    root = project_root(manifest)
    results_path = Path(manifest["_paths"]["results"])
    if results is None:
        if not results_path.is_file():
            return {"generated": 0, "artifacts": []}
        results = read_json(results_path)
    build = Path(manifest["_paths"]["build"])
    reports = Path(manifest["_paths"]["reports"])
    from fv_common import is_concise
    concise = is_concise(manifest)
    wave_dir = Path(manifest["_paths"].get("waveforms") or (reports / "waveforms"))
    if concise:
        return _generate_concise(manifest, results, root, build, wave_dir)
    wave_dir.mkdir(parents=True, exist_ok=True)
    contract = None
    cpath = Path(manifest["_paths"].get("contract", ""))
    if cpath.is_file():
        try:
            contract = read_json(cpath)
        except Exception:
            contract = None
    artifacts = []
    for prop in results.get("properties") or []:
        pid = str(prop.get("id", "?"))
        status = str(prop.get("status", "UNKNOWN"))
        candidates = _trace_candidates(prop, root, build)
        cand = candidates[0] if candidates else None
        entry = {"property": pid, "status": status, "kind": prop.get("kind"), "role": prop.get("role")}
        out_vcd = wave_dir / f"{pid}.vcd"
        out_gtkw = wave_dir / f"{pid}.gtkw"
        out_signals = wave_dir / f"{pid}.signals.json"
        try:
            if cand and cand.is_file():
                kind, note = _materialize_vcd(cand, out_vcd)
                entry["vcd_source"] = rel_to(root, cand)
                entry["vcd_kind"] = kind
                if note:
                    entry["note"] = note
                if kind not in ("trace", "fst_converted"):
                    write_text(out_vcd, _synthetic_vcd(pid, status, prop, manifest, contract))
                    entry["vcd_kind"] = "synthetic_no_trace"
            else:
                write_text(out_vcd, _synthetic_vcd(pid, status, prop, manifest, contract))
                entry["vcd_kind"] = "synthetic_no_trace"
                entry["note"] = "No backend trace VCD found; generated synthetic sanity VCD so evidence always includes VCD and GTKW."
            vcd = _parse_vcd(out_vcd)
            signals = _pick_relevant_vcd_signals(prop, vcd, manifest, contract)
            summary = _counterexample_summary(vcd, signals)
            title = f"{pid} {status}"
            if entry.get("vcd_kind") == "synthetic_no_trace":
                title = f"SYNTHETIC {title} (not a verification trace)"
            _write_gtkw(out_gtkw, out_vcd, title, signals, vcd)
            trace_kind = "none"
            if entry.get("vcd_kind") in ("trace", "fst_converted"):
                if status == "FAIL":
                    trace_kind = "counterexample"
                elif status == "COVERED":
                    trace_kind = "cover_witness"
                elif status in ("ASSUMED", "VACUOUS"):
                    trace_kind = "assumption_witness"
                elif status in ("PROVEN", "VACUOUS_PASS", "PROVEN_UNREACHABLE"):
                    # A passing proof has no trace; anything found is an
                    # induction counterexample, not evidence of the pass.
                    trace_kind = "induction_counterexample"
                else:
                    trace_kind = "trace"
            elif entry.get("vcd_kind") == "synthetic_no_trace":
                trace_kind = "synthetic"
            evidence_class = ("verification_trace"
                              if trace_kind in ("counterexample", "cover_witness",
                                                "assumption_witness", "trace",
                                                "induction_counterexample")
                              else "illustrative")
            if trace_kind == "synthetic":
                entry["synthetic"] = True
            entry["trace_kind"] = trace_kind
            entry["evidence_class"] = evidence_class
            write_text(out_signals, json.dumps({"property": pid, "status": status, "trace_kind": trace_kind, "evidence_class": evidence_class, "signals": signals, "expr_signals": _expr_signals(prop), "counterexample_summary": summary}, indent=2) + "\n")
            entry["vcd"] = rel_to(root, out_vcd)
            entry["gtkw"] = rel_to(root, out_gtkw)
            entry["signals_json"] = rel_to(root, out_signals)
            entry["signals_of_interest"] = signals
            entry["counterexample_summary"] = summary
            entry["evidence"] = "waveform+vcd+gtkw" if evidence_class == "verification_trace" else "illustrative_waveform"
        except Exception as exc:
            entry["evidence"] = "waveform_error"
            entry["error"] = str(exc)
            try:
                if not out_vcd.exists():
                    write_text(out_vcd, _synthetic_vcd(pid, status, prop, manifest, contract))
                    entry["vcd"] = rel_to(root, out_vcd)
            except Exception:
                pass
        artifacts.append(entry)
    index = {"schema_version": "1.0", "generated": len(artifacts), "artifacts": artifacts}
    write_text(wave_dir / "index.json", json.dumps(index, indent=2) + "\n")
    return index
