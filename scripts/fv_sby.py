"""SymbiYosys backend (default).

SymbiYosys has no ``sat -set-at`` equivalent, so the backend generates a small
driver wrapper that makes reset and ``fv_start`` functions of a cycle counter:
reset is active for ``reset_cycles`` and ``fv_start`` is low on cycle 0 and high
afterwards.  With ``scope.reset_plan`` = ``free`` (the default) the reset is an
unconstrained input (``fv_rst_free``) after the initial reset, in BMC and in
induction, so mid-run resets are explored exactly like a commercial tool with
a free reset.  ``initial_only`` ties the reset inactive after the initial reset
(and throughout induction).  Designs that declare more than one clock run with
``multiclock on`` so every clock domain advances independently.

One ``.sby`` file is generated per property and phase (BMC, induction/cover).
If ``sby`` is not installed, the backend reports a clear configuration error;
``fv.py doctor`` shows the same information before a run starts.
"""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    eprint,
    project_root,
    rel_to,
    run_cmd,
    sanitize,
    write_text,
)
from fv_render import (
    _design_clock,
    _design_reset,
    _port_decl,
    _reset_active_expr,
    _reset_cycles,
    depth_error,
    derived_clocks,
    is_multiclock,
    reset_entries,
    reset_plan_mode,
)
from fv_yosys import generated_files, harness_files, read_commands


def available() -> bool:
    return shutil.which("sby") is not None


def _qpath(path: Path | str) -> str:
    s = str(path)
    return f'"{s}"' if any(c.isspace() for c in s) else s


def _reset_plan(harness: dict[str, Any]) -> str:
    return reset_plan_mode({"reset_plan": (harness.get("formal") or {}).get("reset_plan")})


def _tag(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_").lower() or "x"


def _driver_lines(design: dict[str, Any], prop: dict[str, Any], induction: bool,
                  plan: str = "free", multiclock: bool = False
                  ) -> tuple[list[str], list[str], set[str]]:
    """Environment driver of a wrapper: (lines, extra wrapper inputs, driven ports).

    * Derived synchronous clocks are generated from their source clock (they
      are not free inputs): first rise on the divide_by-th source rising edge,
      high for floor(divide_by/2) source cycles.
    * EVERY declared reset gets its own initial phase: active for its own
      ``cycles`` edges of its own clock, counted from time 0, independently
      per domain.  Afterwards it is a free input (``free``; registered on its
      own clock edge under multiclock so it never glitches between edges) or
      held inactive (``initial_only``).  Induction starts from an arbitrary
      state, so only the post-initial behaviour is modelled there.
    * ``fv_start`` is low until the first edge of the property clock.
    """
    clock, edge = _design_clock(design, prop)
    lines: list[str] = []
    inputs: list[str] = []
    driven: set[str] = set()

    for dclk in derived_clocks(design):
        n = int(dclk["divide_by"])
        high = n // 2
        t = _tag(dclk["signal"])
        src = dclk.get("source_signal")
        if not src:
            raise FvError(f"derived clock {dclk['name']!r}: unknown source {dclk.get('source')!r}")
        lines += [
            f"  // derived clock {dclk['signal']} = {src} / {n}",
            f"  logic [7:0] fv_dv_{t};",
            f"  initial fv_dv_{t} = 8'd0;",
            f"  logic fv_dr_{t};",
            f"  initial fv_dr_{t} = 1'b0;",
            f"  always_ff @(posedge {src}) begin",
            f"    fv_dv_{t} <= (fv_dv_{t} == 8'd{n - 1}) ? 8'd0 : fv_dv_{t} + 8'd1;",
            f"    if (fv_dv_{t} == 8'd{n - 1}) fv_dr_{t} <= 1'b1;",
            "  end",
            f"  wire {dclk['signal']} = fv_dr_{t} && (fv_dv_{t} < 8'd{high});",
        ]
        driven.add(dclk["signal"])

    decls: list[str] = []
    reset_lines_start = len(lines)
    for rst in reset_entries(design):
        sig = rst["signal"]
        if sig in driven:
            continue
        t = _tag(sig)
        active_value = 0 if rst["active"] == "low" else 1
        inactive_value = 1 - active_value
        rclk = rst.get("clock_signal") or clock
        redge = rst.get("clock_edge") or "posedge"
        if plan == "free":
            inputs.append(f"fv_rst_free_{t}")
            after = f"fv_rst_free_{t}"
            if multiclock:
                lines += [
                    f"  logic fv_rst_q_{t};",
                    f"  initial fv_rst_q_{t} = 1'b{inactive_value};",
                    f"  always_ff @({redge} {rclk}) fv_rst_q_{t} <= fv_rst_free_{t};",
                ]
                after = f"fv_rst_q_{t}"
        else:
            after = f"1'b{inactive_value}"
        if induction:
            lines.append(f"  wire {sig} = {after};")
        else:
            deps = [f"fv_rd_{_tag(d)}" for d in rst.get("release_after") or []]
            dep_cond = "".join(f" && {d}" for d in deps)
            # fv_rd_<t>: this reset finished its initial phase.  It is set at
            # an edge of the reset's own clock once its own cycles have passed
            # and every release_after prerequisite has been released, so the
            # release itself is registered and never glitches.
            decls += [
                f"  logic [15:0] fv_rc_{t};",
                f"  initial fv_rc_{t} = 16'd0;",
                f"  logic fv_rd_{t};",
                f"  initial fv_rd_{t} = 1'b0;",
            ]
            lines += [
                f"  always_ff @({redge} {rclk}) begin",
                f"    if (fv_rc_{t} != 16'hffff) fv_rc_{t} <= fv_rc_{t} + 16'd1;",
                f"    if (!fv_rd_{t} && (fv_rc_{t} + 16'd1) >= 16'd{int(rst['cycles'])}{dep_cond})"
                f" fv_rd_{t} <= 1'b1;",
                "  end",
                f"  wire {sig} = fv_rd_{t} ? {after} : 1'b{active_value};",
            ]
        driven.add(sig)
    # Declare every reset-phase register before any release condition reads it.
    lines[reset_lines_start:reset_lines_start] = decls

    if induction:
        lines.append("  wire fv_start = 1'b1;")
    else:
        lines += [
            "  logic [15:0] fv_cycle;",
            "  initial fv_cycle = 16'd0;",
            f"  always_ff @({edge} {clock}) begin",
            "    if (fv_cycle != 16'hffff) fv_cycle <= fv_cycle + 16'd1;",
            "  end",
            "  wire fv_start = (fv_cycle != 16'd0);",
        ]
    return lines, inputs, driven


def _wrapper(harness: dict[str, Any], prop: dict[str, Any], top_module: str,
             induction: bool, cover: bool, multiclock: bool | None = None) -> str:
    design = harness.get("design") or {}
    interface = harness.get("interface") or {}
    plan = _reset_plan(harness)
    driver, extra_inputs, driven = _driver_lines(
        design, prop, induction, plan,
        is_multiclock(design) if multiclock is None else multiclock)
    oracle = list(prop.get("oracle_inputs") or [])
    ports = list(interface.get("ports") or [])
    input_ports = [p for p in ports
                   if p.get("direction") == "input" and p["name"] not in driven]
    output_ports = [p for p in ports if p.get("direction") != "input"]
    lines = [
        f"// SymbiYosys wrapper for {prop['id']}: {prop.get('title', '')}",
        f"module {top_module} (",
    ]
    decls = ["  " + _port_decl(p, "input") for p in input_ports]
    decls.extend(f"  input logic {name}" for name in extra_inputs + oracle)
    decls.extend("  " + _port_decl(p, "output") for p in output_ports)
    lines.append(",\n".join(decls))
    lines.append(");")
    lines.extend(driver)
    conns = []
    for p in ports:
        name = p["name"]
        conns.append(f".{name}({name})")
    lines.append(f"  (* keep *) {design['top']} {_param_override(design)} u_dut ("
                 + ", ".join(conns) + ");")
    has_assumptions = bool((harness.get("files") or {}).get("assumptions"))
    if has_assumptions:
        aconns = [f".{p['name']}({p['name']})" for p in ports] + [".fv_start(fv_start)"]
        lines.append("  (* keep *) fv_assume_all u_assume ("
                     + ", ".join(aconns) + ");")
    monitor = str(prop["monitor"])
    mconns = [f".{p['name']}({p['name']})" for p in ports] + [".fv_start(fv_start)"]
    mconns.extend(f".{name}({name})" for name in oracle)
    if cover:
        mconns.append(".fv_cover(fv_cover)")
        lines.append("  logic fv_cover;")
    lines.append(f"  (* keep *) {monitor} u_mon (" + ", ".join(mconns) + ");")
    if cover:
        # Covers stay combinational, also under multiclock: a clocked cover would need
        # one more edge of its own clock (two global steps) to observe the same state.
        lines.append("  always @* begin")
        lines.append("    cover(fv_cover);")
        lines.append("  end")
    lines.append("endmodule")
    lines.append("")
    return "\n".join(lines)


def _param_override(design: dict[str, Any]) -> str:
    params = design.get("parameters") or {}
    if not params:
        return ""
    pairs = ", ".join(f".{name}({int(value)})" for name, value in params.items())
    return f" #({pairs})"


def _read_command(harness: dict[str, Any], files: list[Path], multiclock: bool = False,
                  generated: list[Path] | None = None) -> str:
    # Monitors clock their checks on the property edge (fv_render._check_block).
    return read_commands(harness, files, generated or [],
                         ["-DFV_MULTICLOCK"] if multiclock else [])


def _sby_text(harness: dict[str, Any], prop: dict[str, Any], mode: str,
              depth: int, files: list[Path], cfg: dict[str, Any],
              top: str | None = None, multiclock: bool = False,
              generated: list[Path] | None = None) -> str:
    formal = harness.get("formal") or {}
    engine = str(cfg.get("engine") or formal.get("sby_engine") or "smtbmc")
    options = [
        "[options]",
        f"mode {mode}",
        f"depth {depth}",
    ]
    if multiclock:
        # Every clock is an independent input; sby inserts clk2fflogic.
        options.append("multiclock on")
    lines = options + [
        "",
        "[engines]",
        engine,
        "",
        "[script]",
        _read_command(harness, files, multiclock, generated),
        f"prep -top {top or prop['top']} -flatten",
    ]
    # With multiclock on, sby models clocks and async resets with clk2fflogic;
    # async2sync would collapse them.  This is not CDC/RDC closure.
    if not multiclock:
        lines.append("async2sync")
    lines += [
        "memory_map",
        "opt -fast",
        "",
    ]
    return "\n".join(lines)


def _completed_steps(output: str) -> int:
    """Steps smtbmc finished before it was stopped (0 when the log shows none)."""
    steps = [int(m.group(1)) for m in
             re.finditer(r"Checking (?:assertions|assumptions|cover reachability|cover)[^\n]*?in step (\d+)",
                         output)]
    return max(steps) if steps else 0


def _parse(output: str, mode: str) -> dict[str, Any]:
    lines = output.splitlines()
    has_timeout = any(re.search(r"DONE\s+\(TIMEOUT", line, re.I) for line in lines)
    has_error = any(re.search(r"DONE\s+\(ERROR", line, re.I) for line in lines)
    has_pass = bool(re.search(r"DONE\s+\(PASS", output, re.I) or "no model found: SUCCESS!" in output)
    has_fail = bool(re.search(r"DONE\s+\(FAIL", output, re.I) or "model found: FAIL!" in output)
    has_proven = "Induction step proven: SUCCESS!" in output
    if has_pass and has_fail:
        return {"result": "error", "line": "conflicting SBY markers",
                "detail": "log contains both PASS and FAIL markers"}
    if has_proven and has_fail:
        return {"result": "error", "line": "conflicting SBY markers",
                "detail": "log contains both proven and fail markers"}
    if has_timeout:
        return {"result": "timeout", "line": next(line.strip() for line in lines if re.search(r"DONE\s+\(TIMEOUT", line, re.I))}
    if has_error and not (has_pass or has_fail or has_proven):
        return {"result": "error", "line": next(line.strip() for line in lines if re.search(r"DONE\s+\(ERROR", line, re.I))}
    if has_proven:
        return {"result": "proven", "line": "Induction step proven: SUCCESS!"}
    if has_pass:
        return {"result": "pass", "line": next(
            (x.strip() for x in lines if re.search(r"DONE\s+\(PASS", x, re.I) or "no model found: SUCCESS!" in x), "PASS")}
    if has_fail:
        return {"result": "fail", "line": next(
            (x.strip() for x in lines if re.search(r"DONE\s+\(FAIL", x, re.I) or "model found: FAIL!" in x), "FAIL")}
    if has_error:
        return {"result": "error", "line": next(line.strip() for line in lines if re.search(r"DONE\s+\(ERROR", line, re.I))}
    return {"result": "unknown", "line": ""}


def _counterexample(output: str, build: Path | None = None, limit: int = 160) -> list[str]:
    rows = [line.rstrip() for line in output.splitlines()
            if re.match(r"^\s*\d+\s+[\\$A-Za-z_]", line)]
    traces: list[str] = []
    if build is not None:
        for vcd in sorted(build.rglob("trace*.vcd")):
            traces.append(f"trace_vcd: {vcd}")
        for fst in sorted(build.rglob("trace*.fst")):
            traces.append(f"trace_fst: {fst}")
        for yw in sorted(build.rglob("trace*.yw")):
            traces.append(f"trace_yw: {yw}")
        for tb in sorted(build.rglob("trace_tb.v")):
            traces.append(f"trace_tb: {tb}")
    seen = set()
    uniq_traces = []
    for t in traces:
        if t not in seen:
            seen.add(t)
            uniq_traces.append(t)
    if rows:
        out = uniq_traces + rows
        return out[-limit:] if len(out) > limit else out
    if build is not None:
        for tb in sorted(build.rglob("trace_tb.v")):
            try:
                tb_lines = tb.read_text(encoding="utf-8", errors="replace").splitlines()
            except Exception:
                continue
            excerpt: list[str] = []
            for line in tb_lines:
                s2 = line.rstrip()
                if not s2:
                    continue
                if re.search(r"\b(state \d+|PI_|UUT\.|cycle ==|Assert failed|initial begin|anyinit)", s2):
                    excerpt.append(s2[:220])
                if len(excerpt) >= limit:
                    break
            if excerpt:
                out = uniq_traces + excerpt
                return out[-limit:] if len(out) > limit else out
    return uniq_traces


def _find_log(build: Path, stem: str) -> Path | None:
    for candidate in (build / stem / "logfile.txt", build / "logfile.txt"):
        if candidate.is_file():
            return candidate
    hits = sorted(build.rglob("logfile.txt"), key=lambda p: p.stat().st_mtime, reverse=True)
    return hits[0] if hits else None


def clear_property_outputs(build: Path, logs: Path, file_san: str) -> None:
    """Delete everything a previous run left for this property (traces, logs)."""
    for phase in ("bmc", "induct"):
        work = build / phase
        if work.is_dir():
            shutil.rmtree(work, ignore_errors=True)
        for name in (f"{phase}.sby", f"{phase}_top.sv"):
            try:
                (build / name).unlink()
            except FileNotFoundError:
                pass
        try:
            (logs / f"{file_san}.{phase}.log").unlink()
        except FileNotFoundError:
            pass


_SBY_PREFIX_RE = re.compile(r"^SBY\s+[0-9:]+\s+\[[^\]]*\]\s+(?:\w+:\s+)?")
# Yosys frontend errors with a known cause, and what to do about them.
_YOSYS_HINTS = (
    ("TOK_IMPORT", "the Yosys built-in frontend does not support package imports "
                   "(`import pkg::*;`); read the RTL with a SystemVerilog frontend "
                   "(yosys-slang `read_slang`, or sv2v first) or use the q3aformal backend"),
)


def _first_error(output: str) -> str:
    """The first Yosys/SBY error line of a failed run (not SBY's closing summary)."""
    for raw in output.splitlines():
        line = _SBY_PREFIX_RE.sub("", raw.strip())
        if "ERROR:" not in line or line.startswith("task failed") or "DONE (" in line:
            continue
        for key, hint in _YOSYS_HINTS:
            if key in line:
                return f"{line} ({hint})"
        return line
    return ""


def run_property(harness: dict[str, Any], prop: dict[str, Any], cfg: dict[str, Any],
                 depth: int | None = None, timeout_s: int | None = None,
                 induction: bool | None = None, quiet: bool = False) -> dict[str, Any]:
    if not available():
        raise FvError(
            "SymbiYosys backend selected but `sby` is not on PATH. "
            "Install OSS CAD Suite or select the 'yosys' backend in formal/tools.json."
        )
    root = Path(harness["_root"])
    design = harness.get("design") or {}
    formal = harness.get("formal") or {}
    pid = str(prop["id"])
    file_san = str(prop.get("file_san") or sanitize(pid).lower())
    paths = harness.get("_paths") or {}
    build = Path(paths.get("build") or (root / "formal" / "build")) / "sby" / file_san
    logs = Path(paths.get("reports") or (root / "formal" / "reports")) / "logs"
    build.mkdir(parents=True, exist_ok=True)
    logs.mkdir(parents=True, exist_ok=True)

    actual_depth = int(depth or prop.get("depth") or formal.get("depth") or 12)
    actual_timeout = int(timeout_s or formal.get("timeout_s") or cfg.get("timeout_s") or 300)
    want_induction = bool(formal.get("induction", True) if induction is None else induction)
    want_induction = want_induction and bool(prop.get("induction", True))
    mode = str(prop.get("mode") or "assert")
    cover = mode in ("cover", "assume")
    engine = str(cfg.get("engine") or formal.get("sby_engine") or "smtbmc")
    reset_cycles = int(prop.get("reset_cycles") or _reset_cycles(design, prop))
    multiclock = is_multiclock(design)
    clear_property_outputs(build, logs, file_san)

    problem = depth_error(prop, actual_depth, reset_cycles)
    if not problem:
        try:
            _reset_plan(harness)
        except FvError as exc:
            problem = str(exc)
    if problem:
        if not quiet:
            eprint(f"[{pid}] ERROR: {problem}")
        return {
            "id": pid, "kind": prop.get("kind"), "role": prop.get("role"), "mode": mode,
            "depth": actual_depth, "effective_depth": actual_depth,
            "min_depth": prop.get("min_depth"), "reset_cycles": reset_cycles,
            "timeout_s": actual_timeout, "backend": cfg.get("name"), "engine": engine,
            "file_san": file_san, "multiclock": multiclock,
            "reset_plan": formal.get("reset_plan"),
            "bmc": None, "induction": None, "counterexample": [],
            "status": "ERROR", "error": problem, "elapsed_s": 0.0,
        }

    def run_phase(phase: str, ind: bool) -> dict[str, Any]:
        phase_top = f"{prop['top']}_{phase}"
        wrapper = build / f"{phase}_top.sv"
        write_text(wrapper, _wrapper(harness, prop, phase_top, ind, cover, multiclock))
        files = harness_files(harness, prop) + [wrapper]
        sby_mode = "cover" if cover else ("prove" if ind else "bmc")
        sby_file = build / f"{phase}.sby"
        write_text(sby_file, _sby_text(harness, prop, sby_mode, actual_depth, files, cfg,
                                       top=phase_top, multiclock=multiclock,
                                       generated=generated_files(harness, prop) + [wrapper]))
        if not quiet:
            eprint(f"[{pid}] sby {phase} mode={sby_mode} depth={actual_depth}")
        res = run_cmd(["sby", "-f", str(sby_file)], cwd=build, timeout_s=actual_timeout)
        output = res.get("output") or ""
        log_path = _find_log(build, phase)
        if log_path:
            output += "\n" + log_path.read_text(encoding="utf-8", errors="replace")
        log_file = logs / f"{file_san}.{phase}.log"
        write_text(log_file, output)
        parsed = _parse(output, sby_mode)
        return {
            "result": parsed["result"],
            "line": parsed.get("line", ""),
            "returncode": res.get("returncode"),
            "timed_out": bool(res.get("timed_out")),
            "elapsed_s": res.get("elapsed_s"),
            "script": rel_to(root, sby_file),
            "log": rel_to(root, log_file),
            "wrapper": rel_to(root, wrapper),
            "output": output,
        }

    bmc = run_phase("bmc", False)
    if not multiclock and "also used with opposite polarity" in (bmc.get("output") or ""):
        # The target's RTL clocks flops on both edges of a declared clock: model the
        # clock as a free input (multiclock on, clk2fflogic) instead of failing in prep.
        multiclock = True
        if not quiet:
            eprint(f"[{pid}] RTL uses both edges of a clock: re-running with multiclock on")
        bmc = run_phase("bmc", False)
    result: dict[str, Any] = {
        "id": pid,
        "kind": prop.get("kind"),
        "role": prop.get("role"),
        "mode": mode,
        "depth": actual_depth,
        "reset_cycles": reset_cycles,
        "effective_depth": actual_depth,
        "min_depth": prop.get("min_depth"),
        "timeout_s": actual_timeout,
        "backend": cfg.get("name"),
        "engine": engine,
        "file_san": file_san,
        "multiclock": multiclock,
        "reset_plan": formal.get("reset_plan"),
        "bmc": {k: bmc.get(k) for k in
                ("result", "line", "returncode", "timed_out", "elapsed_s", "script", "log")},
        "induction": None,
        "counterexample": [],
        "status": "ERROR",
        "error": "",
        "elapsed_s": bmc.get("elapsed_s") or 0.0,
    }
    if bmc.get("timed_out") or bmc["result"] == "timeout":
        result["status"] = "TIMEOUT"
        # Report the bound actually checked, not the one requested: smtbmc logs
        # "Checking ... in step N" before step N, so steps 0..N-1 were completed.
        result["effective_depth"] = _completed_steps(bmc.get("output") or "")
        result["error"] = (f"BMC timed out after {actual_timeout}s "
                           f"(completed {result['effective_depth']} of {actual_depth} steps)")
        result["counterexample"] = _counterexample(bmc.get("output") or "", build)
        return result
    if bmc["result"] == "error":
        result["status"] = "ERROR"
        result["error"] = _first_error(bmc.get("output") or "") or bmc.get("line") or "sby reported an error"
        return result
    if bmc["result"] == "unknown":
        result["status"] = "ERROR"
        result["error"] = "no sby result line in the log; inspect " + str(bmc.get("log"))
        return result

    if cover:
        reachable = bmc["result"] == "pass"
        result["counterexample"] = _counterexample(bmc.get("output") or "", build)
        result["status"] = (("COVERED" if mode == "cover" else "ASSUMED")
                            if reachable else
                            ("NOT_REACHED_WITHIN_BOUND" if mode == "cover" else "VACUOUS"))
        result["status_reason"] = (
            "Witness found within bound." if reachable else
            "No witness found within bound; this is not a proof of unreachability.")
        if not quiet:
            eprint(f"[{pid}] {result['status']} ({result['elapsed_s']}s)")
        return result

    if bmc["result"] == "fail":
        result["status"] = "FAIL"
        result["counterexample"] = _counterexample(bmc.get("output") or "", build)
        result["error"] = bmc.get("line") or "sby found a counterexample"
        return result

    result["status"] = "BMC_PASS"
    if not want_induction:
        return result
    induct = run_phase("induct", True)
    result["elapsed_s"] = round(float(result["elapsed_s"]) + float(induct.get("elapsed_s") or 0), 3)
    result["induction"] = {
        "result": induct["result"],
        "line": induct.get("line", ""),
        "returncode": induct.get("returncode"),
        "timed_out": bool(induct.get("timed_out")),
        "elapsed_s": induct.get("elapsed_s"),
        "script": induct.get("script"),
        "log": induct.get("log"),
    }
    if induct.get("timed_out") or induct["result"] == "timeout":
        result["induction"]["reason"] = f"induction timed out after {actual_timeout}s"
    elif induct["result"] in ("proven", "pass"):
        result["status"] = "PROVEN"
    elif induct["result"] == "error":
        result["induction"]["reason"] = induct.get("line") or "sby error during induction"
    elif induct["result"] == "unknown":
        result["induction"]["reason"] = "no induction result line in the sby log"
    else:
        result["induction"]["reason"] = (induct.get("line")
                                          or "induction did not prove the property")
        if induct["result"] == "fail" and not result["counterexample"]:
            result["counterexample"] = _counterexample(induct.get("output") or "", build)
    if not quiet:
        eprint(f"[{pid}] {result['status']} ({result['elapsed_s']}s)")
    return result
