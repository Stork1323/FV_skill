"""Q3AFORMAL backend.

Integrates Q3AFORMAL (manifest-driven formal tool) as a backend. For each
property we generate a small .q3a manifest pointing at the DUT sources and the
generated SVA checker, then run `q3aformal-sourcecheck prove ... --property ...`.

Q3AFORMAL reports JSON on stdout with statuses such as PROVEN/FAIL/COVERED/
BOUNDED_PASS/UNKNOWN/TIMEOUT. Exit codes: 0 conclusive, 1 incomplete, 2
setup/input, 3 engine/evidence error.
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path
from typing import Any

from fv_common import FvError, eprint, project_root, rel_to, run_cmd, sanitize, write_text


STATUS_MAP = {
    "PROVEN": "PROVEN",
    "FAIL": "FAIL",
    "COVERED": "COVERED",
    "UNREACHABLE": "PROVEN_UNREACHABLE",
    "BOUNDED_PASS": "BMC_PASS",
    "BOUNDED_FAIL": "FAIL",
    "BOUNDED_COVER_MISS": "NOT_REACHED_WITHIN_BOUND",
    "UNKNOWN": "ERROR",
    "TIMEOUT": "TIMEOUT",
    "RESOURCE_LIMIT": "TIMEOUT",
    "CANCELLED": "TIMEOUT",
    "SETUP_ERROR": "ERROR",
    "ELABORATION_ERROR": "ERROR",
    "UNSUPPORTED": "ERROR",
    "ENGINE_ERROR": "ERROR",
}


def available() -> bool:
    return shutil.which("q3aformal-sourcecheck") is not None or shutil.which("q3aformal") is not None


def _exe(cfg: dict[str, Any]) -> str:
    exe = str(cfg.get("executable") or "q3aformal-sourcecheck")
    found = shutil.which(exe)
    if found:
        return found
    # Common fallback names
    for alt in ("q3aformal", "q3aformal-sourcecheck"):
        found = shutil.which(alt)
        if found:
            return found
    raise FvError(f"q3aformal executable {exe!r} not found")


def _qpath(path: Path | str) -> str:
    s = str(path)
    return s.replace('"', '\\"')


def _manifest_text(harness: dict[str, Any], prop: dict[str, Any], checker_src: str, dut_sources: list[str], profile: str, engine: str, depth: int) -> str:
    design = harness.get("design") or {}
    top = str(design.get("top") or harness.get("interface", {}).get("top") or "top")
    lines = [
        "Q3AFORMAL_PROJECT 2",
        f"top {top}",
    ]
    for src in dut_sources:
        lines.append(f'source systemverilog "{_qpath(src)}"')
    lines.append(f'source systemverilog "{_qpath(checker_src)}"')
    lines.append(f"option profile {profile}")
    lines.append(f"option engine {engine}")
    lines.append(f"option depth {int(depth)}")
    return "\n".join(lines) + "\n"


def _collect_dut_sources(harness: dict[str, Any]) -> list[str]:
    root = Path(harness["_root"])
    files = harness.get("files") or {}
    out: list[str] = []
    for raw in files.get("dut") or []:
        p = Path(raw)
        p = p if p.is_absolute() else (root / p)
        out.append(str(p))
    return out


def _checker_source(harness: dict[str, Any]) -> str:
    root = Path(harness["_root"])
    files = harness.get("files") or {}
    sva = files.get("sva_checker")
    if not sva:
        raise FvError("harness missing files.sva_checker for q3aformal backend")
    p = Path(sva)
    p = p if p.is_absolute() else (root / p)
    return str(p)


def _property_name(prop: dict[str, Any], properties_json: dict[str, Any] | None) -> str:
    """Map contract property id to Q3AFORMAL property name.

    Q3AFORMAL bind can prefix names with bind instance (e.g. fv_bind.fv_prp_...).
    We try exact label, then bind-prefixed, then suffix match.
    """
    pid = str(prop.get("id") or "")
    # Our render uses label fv_<sanitized_id>
    label = "fv_" + re.sub(r"[^A-Za-z0-9_]+", "_", pid).strip("_").lower()
    if not label or label == "fv_":
        label = pid
    candidates = {label, pid, pid.lower(), label.lower()}
    if not properties_json:
        return label
    names = [str(p.get("name") or "") for p in (properties_json.get("properties") or [])]
    # exact
    for n in names:
        if n in candidates or n.lower() in {c.lower() for c in candidates}:
            return n
    # suffix match (bind prefix)
    for n in names:
        nl = n.lower()
        for c in candidates:
            cl = c.lower()
            if nl == cl or nl.endswith("." + cl) or nl.endswith(cl):
                return n
    # fallback: best contains
    for n in names:
        if label.lower() in n.lower() or pid.lower().replace("-", "_") in n.lower():
            return n
    return label


def _parse_json_stdout(output: str) -> dict[str, Any] | None:
    # q3aformal prints JSON on stdout; take last JSON object line/block
    text = output.strip()
    if not text:
        return None
    # try whole output
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass
    # try lines from bottom
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                return obj
        except Exception:
            continue
    # try finding last {...}
    m = None
    for m in re.finditer(r"\{.*\}", text, re.DOTALL):
        pass
    if m:
        try:
            obj = json.loads(m.group(0))
            if isinstance(obj, dict):
                return obj
        except Exception:
            pass
    return None


def _counterexample_from_output(output: str, limit: int = 160) -> list[str]:
    rows = []
    for line in output.splitlines():
        s = line.rstrip()
        if re.search(r"Q3A_.*TRACE|counterexample|witness|frame=|name=.*value=", s, re.I):
            rows.append(s)
        elif re.match(r"^\s*\d+\s+[A-Za-z_]", s):
            rows.append(s)
    return rows[-limit:]


def _mode_status(status: str, mode: str) -> str:
    mapped = STATUS_MAP.get(status.upper(), "ERROR")
    if mode == "cover":
        if mapped == "PROVEN_UNREACHABLE":
            return "PROVEN_UNREACHABLE"
        if mapped == "COVERED":
            return "COVERED"
        if mapped in ("BMC_PASS", "NOT_REACHED_WITHIN_BOUND"):
            return "NOT_REACHED_WITHIN_BOUND"
        if mapped == "FAIL":
            return "NOT_REACHED_WITHIN_BOUND"
        return mapped
    if mode == "assume":
        if mapped in ("COVERED", "PROVEN", "BMC_PASS"):
            return "ASSUMED"
        if mapped in ("FAIL", "NOT_REACHED_WITHIN_BOUND", "PROVEN_UNREACHABLE"):
            return "VACUOUS"
        return mapped
    return mapped


def run_property(harness: dict[str, Any], prop: dict[str, Any], cfg: dict[str, Any],
                 depth: int | None = None, timeout_s: int | None = None,
                 induction: bool | None = None, quiet: bool = False) -> dict[str, Any]:
    root = Path(harness["_root"])
    paths = harness.get("_paths") or {}
    design = harness.get("design") or {}
    formal = harness.get("formal") or {}
    pid = str(prop.get("id"))
    file_san = str(prop.get("file_san") or sanitize(pid).lower())
    mode = str(prop.get("mode") or ("cover" if prop.get("role") == "cover" else "assert"))
    actual_depth = int(depth or prop.get("depth") or formal.get("depth") or 12)
    actual_timeout = int(timeout_s or cfg.get("timeout_s") or formal.get("timeout_s") or 300)
    want_induction = bool(formal.get("induction", True) if induction is None else induction)
    want_induction = want_induction and bool(prop.get("induction", True)) and mode == "assert"

    build_root = Path(paths.get("build") or (root / "formal" / "build")) / "q3aformal" / file_san
    logs_dir = Path(paths.get("reports") or (root / "formal" / "reports")) / "logs"
    build_root.mkdir(parents=True, exist_ok=True)
    logs_dir.mkdir(parents=True, exist_ok=True)

    exe = _exe(cfg)
    profile = str(cfg.get("profile") or design.get("q3a_profile") or "Q3A-P0-R0.9.1")
    engine = str(cfg.get("engine") or "pdr")

    checker_src = _checker_source(harness)
    dut_sources = _collect_dut_sources(harness)

    # Q3AFORMAL requires source paths relative to the manifest and rejects '..'.
    src_stage = build_root / "src"
    src_stage.mkdir(parents=True, exist_ok=True)
    staged: list[str] = []
    used_names: set[str] = set()

    def stage_file(path_str: str, prefix: str = "") -> str:
        src = Path(path_str)
        base = src.name
        name = f"{prefix}{base}" if prefix else base
        if name in used_names:
            stem, suf = Path(name).stem, Path(name).suffix
            i = 2
            while f"{stem}_{i}{suf}" in used_names:
                i += 1
            name = f"{stem}_{i}{suf}"
        used_names.add(name)
        dst = src_stage / name
        shutil.copy2(src, dst)
        return f"src/{name}"

    for i, src in enumerate(dut_sources):
        staged.append(stage_file(src))
    checker_rel = stage_file(checker_src, prefix="checker_")

    # Q3AFORMAL compatibility: expand bind .* and strip unsupported action blocks.
    try:
        checker_dst = build_root / checker_rel
        text = checker_dst.read_text(encoding="utf-8")
        changed = False
        if "(.*)" in text:
            ports = [str(p.get("name")) for p in (harness.get("interface") or {}).get("ports") or [] if p.get("name")]
            top = str((harness.get("design") or {}).get("top") or "")
            if ports and top:
                conns = ", ".join(f".{p}({p})" for p in ports)
                text2 = re.sub(rf"bind\s+{re.escape(top)}\s+(\w+)\s+(\w+)\s*\(\s*\.\*\s*\)\s*;",
                               rf"bind {top} \1 \2 ({conns});", text)
                if text2 != text:
                    text, changed = text2, True
        # Q3AFORMAL P0 parser may reject assertion action blocks like `else $error(...)`.
        text2 = re.sub(r"\)\s*else\s+\$error\s*\(.*?\)\s*;", ");", text, flags=re.DOTALL)
        if text2 != text:
            text, changed = text2, True
        if changed:
            checker_dst.write_text(text, encoding="utf-8")
    except Exception:
        pass

    manifest = build_root / f"{file_san}.q3a"
    write_text(manifest, _manifest_text(harness, prop, checker_rel, staged, profile, engine, actual_depth))

    # Resolve property name as Q3AFORMAL sees it (bind prefix possible)
    props_cmd = [exe, "properties", str(manifest)]
    props_res = run_cmd(props_cmd, cwd=build_root, timeout_s=min(actual_timeout, 60))
    props_json = _parse_json_stdout(props_res.get("output") or "")
    q3a_name = _property_name(prop, props_json)

    def run_phase(phase_engine: str, phase: str, phase_depth: int) -> dict[str, Any]:
        evidence = build_root / phase
        evidence.mkdir(parents=True, exist_ok=True)
        log = logs_dir / f"{file_san}.{phase}.q3a.log"
        cmd = [exe, "prove", str(manifest), "--engine", phase_engine,
               "--property", q3a_name, "--evidence-dir", str(evidence)]
        if phase_engine == "bmc":
            cmd.extend(["--frames", str(phase_depth)])
        elif phase_engine == "induction":
            cmd.extend(["--k", str(max(1, phase_depth))])
        else:
            cmd.extend(["--max-depth", str(phase_depth)])
        if not quiet:
            eprint(f"[{pid}] q3aformal {phase} ({phase_engine})")
        res = run_cmd(cmd, cwd=build_root, timeout_s=actual_timeout)
        output = res.get("output") or ""
        write_text(log, output)
        jout = _parse_json_stdout(output) or {}
        raw_status = str(jout.get("status") or "")
        if not raw_status:
            # fallback: parse text markers
            if re.search(r"\bPROVEN\b", output): raw_status = "PROVEN"
            elif re.search(r"\bFAIL\b", output): raw_status = "FAIL"
            elif re.search(r"\bCOVERED\b", output): raw_status = "COVERED"
            elif re.search(r"\bBOUNDED_PASS\b", output): raw_status = "BOUNDED_PASS"
            elif re.search(r"\bUNREACHABLE\b", output): raw_status = "UNREACHABLE"
            elif res.get("timed_out"): raw_status = "TIMEOUT"
            else: raw_status = "ERROR"
        return {
            "result": raw_status.lower(),
            "status": raw_status.upper(),
            "line": next((l.strip() for l in output.splitlines() if l.strip().startswith("Q3A_") and ("STATUS" in l or "RESULT" in l)), ""),
            "returncode": res.get("returncode"),
            "timed_out": bool(res.get("timed_out")),
            "elapsed_s": res.get("elapsed_s"),
            "log": rel_to(root, log),
            "argv": res.get("argv"),
            "json": jout,
            "output": output,
            "property_name": q3a_name,
        }

    bmc_engine = "bmc" if engine not in ("bmc", "induction", "pdr") else engine
    # For default q3aformal flow, use requested engine for BMC phase; if pdr, it's unbounded-capable.
    first_engine = engine
    bmc = run_phase(first_engine, "bmc", actual_depth)

    result: dict[str, Any] = {
        "id": pid,
        "kind": prop.get("kind"),
        "role": prop.get("role"),
        "mode": mode,
        "depth": actual_depth,
        "reset_cycles": int(design.get("reset_cycles") or (design.get("reset") or {}).get("cycles") or 0),
        "timeout_s": actual_timeout,
        "backend": cfg.get("name") or "q3aformal",
        "bmc": {k: bmc.get(k) for k in ("result", "status", "line", "returncode", "timed_out", "elapsed_s", "log", "argv", "property_name")},
        "induction": None,
        "counterexample": [],
        "status": "ERROR",
        "error": "",
        "elapsed_s": bmc.get("elapsed_s") or 0.0,
    }

    if bmc.get("timed_out"):
        result["status"] = "TIMEOUT"
        result["error"] = f"q3aformal timed out after {actual_timeout}s"
        return result

    raw = str(bmc.get("status") or "ERROR").upper()
    mapped = _mode_status(raw, mode)

    if mapped in ("FAIL", "PROVEN_UNREACHABLE", "NOT_REACHED_WITHIN_BOUND", "VACUOUS"):
        result["counterexample"] = _counterexample_from_output(bmc.get("output") or "")

    if mode in ("cover", "assume"):
        result["status"] = mapped
        if mapped == "ERROR":
            result["error"] = bmc.get("line") or f"q3aformal reported {raw}"
        return result

    # assert
    if mapped == "FAIL":
        result["status"] = "FAIL"
        result["error"] = bmc.get("line") or "q3aformal found a counterexample"
        return result
    if mapped == "PROVEN":
        result["status"] = "PROVEN"
        return result
    if mapped == "BMC_PASS":
        result["status"] = "BMC_PASS"
        if want_induction and first_engine != "pdr":
            induct = run_phase("induction", "induction", max(1, int(cfg.get("induction_k") or 1)))
            result["elapsed_s"] = round(float(result["elapsed_s"]) + float(induct.get("elapsed_s") or 0), 3)
            result["induction"] = {k: induct.get(k) for k in ("result", "status", "line", "returncode", "timed_out", "elapsed_s", "log", "argv", "property_name")}
            iraw = str(induct.get("status") or "ERROR").upper()
            imapped = STATUS_MAP.get(iraw, "ERROR")
            if imapped == "PROVEN":
                result["status"] = "PROVEN"
            elif induct.get("timed_out"):
                result["induction"]["reason"] = f"induction timed out after {actual_timeout}s"
            elif imapped == "FAIL":
                # Induction failure is not a CEX to the safety property
                result["induction"]["reason"] = induct.get("line") or "induction counterexample (not a safety CEX)"
            else:
                result["induction"]["reason"] = induct.get("line") or f"induction reported {iraw}"
        return result

    result["status"] = "ERROR" if mapped == "ERROR" else mapped
    result["error"] = bmc.get("line") or f"q3aformal reported {raw}"
    return result
