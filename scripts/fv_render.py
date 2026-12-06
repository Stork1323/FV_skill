"""Render a validated contract into standard SVA and Yosys monitor RTL.

Two artifacts are produced from the same contract:

* ``fv_sva_checker.sv`` -- portable SystemVerilog assertions bound to the DUT.
  Commercial tools run this file.  It uses standard SVA temporal operators.
* ``generated/`` -- Yosys-compatible immediate-assertion monitors and one
  wrapper top per property.  Yosys cannot elaborate ``assert property`` with
  the temporal subset used here, so the monitors implement the temporal
  semantics explicitly with history/delay registers.

The monitor style is deliberately simple and uniform:

* every monitor has a free input ``fv_start`` controlled by the runner with
  ``sat -set-at``; it is 0 on the first state and 1 afterwards.  This removes
  all dependence on the unconstrained initial value of monitor flops.
* history registers are unconditional; they are only read after ``fv_start``
  is high, so there is no need to reset them.
* trigger/delay registers are gated by the armed signal, and therefore flush
  during reset before any check can observe them.
* a history reference (prev/rose/fell/stable) needs a valid previous sample
  only in the cycle where it is *evaluated*.  Activation conditions (``when``
  and ``trigger``; ``when``/``expr`` for always/cover/assume) are gated by
  ``fv_hist_valid``; consequents evaluated one or more cycles after an armed
  trigger already have a valid sample and are never gated.  The native SVA
  uses the same rule with an explicit ``fv_past_valid_*`` register, so the two
  artifacts are checked under identical activation conditions.
* every assertion with an activation condition gets an auxiliary
  ``ACT-*`` cover, so a vacuous pass is visible on every backend.  An
  activation already stated by a cover (an explicit one, or the ``ACT-*`` of
  an earlier assertion with the same trigger, clock and reset) reuses it.

Only top-level ports and resolved parameters are in scope, so the renderer is
design-independent.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    project_root,
    rel_to,
    sha256_file,
    source_files,
    write_json,
    write_text,
)
from fv_contract import (
    HISTORY_FUNCS,
    Validation,
    arg_type,
    find_calls,
    map_calls,
    validate_design,
)

RENDER_SCHEMA_VERSION = "1.0"


# -- small helpers -------------------------------------------------------------------------------

def _hist_key(arg: str) -> str:
    return re.sub(r"\s+", "", arg or "")


def _sanitize_ident(name: str, upper: bool = False) -> str:
    s = re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_")
    if not s:
        s = "x"
    if s[0].isdigit():
        s = "n_" + s
    return s.upper() if upper else s.lower()


def _unique(name: str, used: set[str]) -> str:
    base = name
    i = 2
    while name in used:
        name = f"{base}_{i}"
        i += 1
    used.add(name)
    return name


def _port_decl(port: dict[str, Any], direction: str, name: str | None = None) -> str:
    dims = " ".join((port.get("dims") or []))
    signed = " signed" if port.get("signed") else ""
    return f"{direction} logic{signed} {dims + ' ' if dims else ''}{name or port['name']}"


def _wire_decl(port: dict[str, Any]) -> str:
    dims = " ".join((port.get("dims") or []))
    signed = " signed" if port.get("signed") else ""
    # Keep DUT outputs that this property does not reference: they are shown in
    # counterexamples, and Yosys would otherwise delete the unused wire.
    return f"(* keep *) logic{signed} {dims + ' ' if dims else ''}{port['name']};"


def _check_interface(interface: dict[str, Any]) -> None:
    top = interface.get("top") or "<top>"
    for p in interface.get("ports") or []:
        name = str(p.get("name") or "")
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", name):
            raise FvError(
                f"top {top}: port {name!r} is not a simple identifier; escaped or "
                "non-ANSI port names are not supported by the generated harness"
            )
        if p.get("direction") == "inout":
            raise FvError(
                f"top {top}: inout port {name!r} is not supported by the formal harness; "
                "split it into input and output ports or add a wrapper"
            )
        if p.get("unpacked_dims"):
            raise FvError(
                f"top {top}: port {name!r} has unpacked dimensions "
                f"{p.get('unpacked_dims')}; only packed ports are supported"
            )
        if not p.get("dims") and int(p.get("width") or 1) > 1:
            raise FvError(
                f"top {top}: port {name!r} has width {p.get('width')} but no packed "
                "dimensions; re-run `fv.py prepare` after fixing the interface extraction"
            )
        if name in ("fv_start", "fv_cover") or name.startswith("fv_"):
            raise FvError(
                f"top {top}: port {name!r} collides with the generated harness prefix 'fv_'"
            )


def _resolve_named(obj_map: list[dict[str, Any]], key: str | None) -> dict[str, Any] | None:
    if not key:
        return None
    for obj in obj_map:
        if str(obj.get("name") or "") == key or str(obj.get("signal") or "") == key:
            return obj
    return None


def _domain_entry(entries: list[dict[str, Any]], domain: str) -> dict[str, Any] | None:
    for entry in entries:
        if str(entry.get("domain") or "") == domain:
            return entry
    return None


def _design_clock(design: dict[str, Any], prop: dict[str, Any] | None = None) -> tuple[str, str]:
    clock = design.get("clock") or {}
    if prop and prop.get("domain") and not prop.get("clock"):
        resolved = _domain_entry(list(design.get("clocks") or []), str(prop["domain"]))
        if resolved:
            clock = resolved
    if prop and prop.get("clock"):
        resolved = _resolve_named(list(design.get("clocks") or []), str(prop.get("clock")))
        if resolved:
            clock = resolved
        else:
            clock = {**clock, "signal": str(prop["clock"])}
    signal = str(clock.get("signal") or "")
    edge = str(clock.get("edge") or "posedge")
    if not signal:
        raise FvError("contract design.clock.signal is empty")
    if edge not in ("posedge", "negedge"):
        raise FvError(f"unsupported clock edge {edge!r}")
    return signal, edge


def _design_reset(design: dict[str, Any], prop: dict[str, Any] | None = None) -> tuple[str, str, str]:
    reset = design.get("reset") or {}
    if prop and prop.get("domain") and not prop.get("reset"):
        resolved = _domain_entry(list(design.get("resets") or []), str(prop["domain"]))
        if resolved:
            reset = resolved
    if prop and prop.get("reset"):
        resolved = _resolve_named(list(design.get("resets") or []), str(prop.get("reset")))
        if resolved:
            reset = resolved
        else:
            reset = {**reset, "signal": str(prop["reset"])}
    signal = str(reset.get("signal") or "")
    active = str(reset.get("active") or "low")
    kind = str(reset.get("kind") or "unknown")
    if not signal:
        raise FvError("contract design.reset.signal is empty; the formal harness needs a reset")
    if active not in ("low", "high"):
        raise FvError(f"unsupported reset polarity {active!r}")
    return signal, active, kind


def _reset_active_expr(design: dict[str, Any], prop: dict[str, Any] | None = None) -> str:
    signal, active, _kind = _design_reset(design, prop)
    return f"!{signal}" if active == "low" else signal


def _reset_cycles(design: dict[str, Any], prop: dict[str, Any] | None = None) -> int:
    """Reset cycles of the property's reset domain (falls back to the default)."""
    reset = design.get("reset") or {}
    if prop and prop.get("domain") and not prop.get("reset"):
        resolved = _domain_entry(list(design.get("resets") or []), str(prop["domain"]))
        if resolved:
            reset = resolved
    if prop and prop.get("reset"):
        resolved = _resolve_named(list(design.get("resets") or []), str(prop["reset"]))
        if resolved:
            reset = resolved
    return int(reset.get("cycles") or design.get("reset_cycles") or
               (design.get("reset") or {}).get("cycles") or 2)


def _expr_view(interface: dict[str, Any]) -> dict[str, Any]:
    """Interface as seen by expressions: real ports plus spec models."""
    models = interface.get("models") or []
    if not models:
        return interface
    return {**interface, "ports": list(interface.get("ports") or []) + list(models)}


def _signal_info(signal: str, interface: dict[str, Any], where: str) -> dict[str, Any]:
    v = Validation()
    info = arg_type(signal, _expr_view(interface), v, where)
    if info is None or v.errors:
        detail = "; ".join(str(e) for e in v.errors) or "unknown signal"
        raise FvError(f"{where}: {detail}")
    return info


def _collect_history(expressions: list[str], interface: dict[str, Any]) -> dict[str, dict[str, Any]]:
    entries: dict[str, dict[str, Any]] = {}
    used: set[str] = set()
    for expr in expressions:
        if not expr:
            continue
        for name, arg, _start, _end in find_calls(expr):
            if name not in HISTORY_FUNCS:
                continue
            key = _hist_key(arg)
            if key in entries:
                continue
            info = _signal_info(arg, interface, f"history argument {name}({arg})")
            ident = _unique("fv_prev_" + _sanitize_ident(arg), used)
            entries[key] = {
                "arg": arg.strip(),
                "dims": list(info.get("dims") or []),
                "width": int(info.get("width") or 1),
                "signed": bool(info.get("signed")),
                "name": ident,
            }
    return entries


def _history_decl(entry: dict[str, Any]) -> str:
    dims = " ".join(entry.get("dims") or [])
    if not dims and int(entry.get("width") or 1) > 1:
        dims = f"[{int(entry['width']) - 1}:0]"
    signed = " signed" if entry.get("signed") else ""
    decl = f"  logic{signed} {dims + ' ' if dims else ''}{entry['name']};"
    init = f"  initial {entry['name']} = '0;"
    return decl + "\n" + init


def _history_block(history: dict[str, dict[str, Any]], clock: str, edge: str,
                   arm: str | None = None) -> str:
    if not history:
        return ""
    lines = [f"  always_ff @({edge} {clock}) begin"]
    if arm:
        lines.append(f"    if ({arm}) begin")
        for entry in history.values():
            lines.append(f"      {entry['name']} <= {entry['arg']};")
        lines.append("    end")
    else:
        for entry in history.values():
            lines.append(f"    {entry['name']} <= {entry['arg']};")
    lines.append("  end")
    return "\n".join(lines)


def substitute_params(expr: str, params: dict[str, Any] | None) -> str:
    """Replace resolved parameter identifiers with their integer values.

    The contract may use top-level parameters (``WIDTH - 1``); the generated
    monitor and checker modules have no parameter declarations, so the values
    must be baked in exactly as the DUT is elaborated.
    """
    if not params:
        return expr

    def repl(match: re.Match) -> str:
        name = match.group(0)
        if name in params:
            return str(int(params[name]))
        return name

    return re.sub(r"(?<![A-Za-z0-9_$\\])[A-Za-z_][A-Za-z0-9_$]*", repl, expr)


def map_expr(expr: str, history: dict[str, dict[str, Any]], mode: str = "monitor",
             params: dict[str, Any] | None = None) -> str:
    """Map the portable functions to monitor RTL or standard SVA."""
    expr = substitute_params(expr, params)
    def mapper(name: str, raw: str, mapped: str) -> str:
        key = _hist_key(raw)
        entry = history.get(key)
        if mode == "sva":
            if name == "prev":
                return f"$past({mapped})"
            if name == "rose":
                return f"$rose({mapped})"
            if name == "fell":
                return f"$fell({mapped})"
            if name == "stable":
                return f"$stable({mapped})"
            if name == "onehot":
                return f"$onehot({mapped})"
            if name == "onehot0":
                return f"$onehot0({mapped})"
            raise FvError(f"internal render error: unsupported function {name}")
        if name in HISTORY_FUNCS and not entry:
            raise FvError(f"internal render error: no history register for {name}({raw})")
        if name == "prev":
            return entry["name"]  # type: ignore[index]
        if name == "rose":
            return f"({mapped} && !{entry['name']})"  # type: ignore[index]
        if name == "fell":
            return f"(!{mapped} && {entry['name']})"  # type: ignore[index]
        if name == "stable":
            return f"({mapped} == {entry['name']})"  # type: ignore[index]
        if name == "onehot":
            return f"$onehot({mapped})"
        if name == "onehot0":
            return f"$onehot0({mapped})"
        raise FvError(f"internal render error: unsupported function {name}")

    return map_calls(expr, mapper)


def _trigger_full(prop: dict[str, Any], history: dict[str, dict[str, Any]],
                  mode: str, params: dict[str, Any] | None = None) -> str:
    trigger = map_expr(str(prop.get("trigger") or ""), history, mode, params)
    when = str(prop.get("when") or "").strip()
    if when:
        return f"({map_expr(when, history, mode, params)}) && ({trigger})"
    return f"({trigger})"


def _disable_default(prop: dict[str, Any]) -> bool:
    if prop.get("kind") == "reset_value":
        return False
    return bool(prop.get("disable_reset", True))


def _has_history(expr: Any) -> bool:
    text = str(expr or "")
    if not text.strip():
        return False
    return any(name in HISTORY_FUNCS for name, _arg, _s, _e in find_calls(text))


def _uses_history(prop: dict[str, Any]) -> bool:
    """Whether the property needs history registers at all.

    ``stability`` uses a history register even though its expression has no
    history function.  Only actual history-dependent functions create a
    previous-cycle dependency; pure combinational helpers such as onehot()
    and onehot0() must not add history registers.
    """
    if prop.get("kind") == "stability":
        return True
    return any(_has_history(prop.get(key)) for key in ("when", "trigger", "expr", "response"))


def _activation_keys(prop: dict[str, Any]) -> tuple[str, ...]:
    """Fields evaluated in the activation (antecedent) cycle."""
    kind = str(prop.get("kind") or "")
    if kind in ("next", "response", "stability"):
        return ("when", "trigger")
    if kind == "reset_value":
        return ()
    return ("when", "expr")


def _activation_uses_history(prop: dict[str, Any]) -> bool:
    """Whether a history reference is evaluated in the activation cycle.

    Only then does the activation need a valid previous sample.  A ``prev()``
    in the consequent of ``next``/``response`` (or the implicit history of
    ``stability``) is read one or more cycles after an armed trigger, so the
    previous sample is always valid and the trigger must not be suppressed --
    otherwise the first cycle after reset release is never checked.
    """
    return any(_has_history(prop.get(key)) for key in _activation_keys(prop))


def _clock_tag(clock: str, edge: str) -> str:
    return _sanitize_ident(f"{clock}_{'n' if edge == 'negedge' else 'p'}")


def _past_valid_name(clock: str, edge: str) -> str:
    return f"fv_past_valid_{_clock_tag(clock, edge)}"


def _reset_inactive_expr(design: dict[str, Any], prop: dict[str, Any] | None = None) -> str:
    signal, active, _ = _design_reset(design, prop)
    return signal if active == "low" else f"!{signal}"


def _sva_history_guard(prop: dict[str, Any], design: dict[str, Any]) -> str:
    """Native-SVA equivalent of the monitor's ``fv_hist_valid``.

    ``$past(1'b1)`` is not a first-cycle guard: by IEEE 1800 the default sampled
    value of a constant is the constant itself.  The checker therefore owns an
    explicit ``fv_past_valid_<clock>`` register (0 on the first tick, 1 after).
    With reset disabling, the previous sample must also be outside reset,
    exactly like the monitor's ``fv_hist_valid <= fv_armed``.
    """
    if not _activation_uses_history(prop):
        return ""
    clock, edge = _design_clock(design, prop)
    parts = [_past_valid_name(clock, edge)]
    # An assumption is enforced from the first edge after reset (its history may be
    # sampled during reset); only checks wait for a previous sample outside reset.
    if _disable_default(prop) and prop.get("role") != "assume":
        parts.append(f"$past({_reset_inactive_expr(design, prop)})")
    return " && ".join(parts)


def _sync_reset_value(prop: dict[str, Any], design: dict[str, Any]) -> bool:
    if prop.get("kind") != "reset_value":
        return False
    _sig, _active, kind = _design_reset(design, prop)
    return kind == "sync"


def _needs_past_valid(prop: dict[str, Any], design: dict[str, Any]) -> bool:
    return bool(_sva_history_guard(prop, design)) or _sync_reset_value(prop, design)


def min_depth(prop: dict[str, Any], reset_cycles: int) -> int:
    """Smallest BMC depth at which the property's check can fire at least once.

    Steps are numbered 1..depth; reset is forced for steps 1..reset_cycles and
    the first armed step is reset_cycles + 1.  A history reference in the
    activation needs one more armed step before it can fire.
    """
    kind = str(prop.get("kind") or "")
    role = str(prop.get("role") or "assert")
    base = int(reset_cycles) + 1
    extra = 1 if _activation_uses_history(prop) else 0
    if role in ("cover", "assume") or kind in ("always", "cover"):
        return base + extra + int(prop.get("window") or 0)
    if kind == "reset_value":
        return base
    if kind == "next":
        return base + 1 + extra
    if kind == "response":
        return base + int(prop.get("max_delay") or 1) + extra
    if kind == "stability":
        return base + int(prop.get("cycles") or 1) + extra
    return base + extra


def depth_error(prop: dict[str, Any], depth: int, reset_cycles: int) -> str | None:
    """Explain why ``depth`` cannot check ``prop`` (None when it can).

    Every path that executes a property (render, every backend, a ``--depth``
    override) must apply this same rule to the *effective* depth.
    """
    need = min_depth(prop, reset_cycles)
    if int(depth) < need:
        return (f"property {prop.get('id')}: effective depth {depth} is too small for kind "
                f"{prop.get('kind')} (needs >= {need} with reset_cycles={reset_cycles}); "
                "the check could never fire, so a pass would be vacuous")
    return None


def reset_plan_mode(contract_or_scope: dict[str, Any] | None) -> str:
    """Normalized ``scope.reset_plan`` mode: ``free`` (default) or ``initial_only``.

    Accepted spellings: a string, ``{"mode": ...}``, or a list of plan items
    where one item carries ``mode``.  ``free``: after the initial
    ``reset_cycles`` the reset is an unconstrained input in BMC and induction.
    ``initial_only``: reset is applied once and then held inactive.
    """
    obj = contract_or_scope or {}
    plan = obj.get("reset_plan") if "reset_plan" in obj else (obj.get("scope") or {}).get("reset_plan")
    mode: Any = None
    if isinstance(plan, str):
        mode = plan
    elif isinstance(plan, dict):
        mode = plan.get("mode")
    elif isinstance(plan, list):
        for item in plan:
            if isinstance(item, dict) and item.get("mode"):
                mode = item.get("mode")
                break
            if isinstance(item, str):
                mode = item
                break
    mode = str(mode or "free").strip().lower()
    if mode not in RESET_PLAN_MODES:
        raise FvError(f"scope.reset_plan mode {mode!r} is not one of {sorted(RESET_PLAN_MODES)}")
    return mode


RESET_PLAN_MODES = {"free", "initial_only"}


def declared_clock_set(design: dict[str, Any]) -> list[tuple[str, str]]:
    """Distinct (signal, edge) pairs declared by the contract design."""
    out: list[tuple[str, str]] = []
    entries = [design.get("clock") or {}] + [c for c in design.get("clocks") or []
                                              if isinstance(c, dict)]
    for c in entries:
        sig = str(c.get("signal") or "")
        if not sig:
            continue
        key = (sig, str(c.get("edge") or "posedge"))
        if key not in out:
            out.append(key)
    return out


def is_multiclock(design: dict[str, Any]) -> bool:
    return len(declared_clock_set(design)) > 1


# -- clock / reset domains -----------------------------------------------------------------------

def clock_entries(design: dict[str, Any]) -> list[dict[str, Any]]:
    """Declared clocks (design.clocks plus design.clock), normalized.

    Each entry: name, signal, edge, domain and, for a derived synchronous
    clock, source (name), source_signal and divide_by.
    """
    raw = [c for c in design.get("clocks") or [] if isinstance(c, dict)]
    primary = design.get("clock") or {}
    if primary.get("signal") and not any(str(c.get("signal")) == str(primary["signal"])
                                         for c in raw):
        raw.insert(0, primary)
    out: list[dict[str, Any]] = []
    for c in raw:
        sig = str(c.get("signal") or "")
        if not sig:
            continue
        out.append({
            "name": str(c.get("name") or sig),
            "signal": sig,
            "edge": str(c.get("edge") or "posedge"),
            "domain": str(c.get("domain") or c.get("name") or sig),
            "source": c.get("source"),
            "divide_by": c.get("divide_by"),
        })
    for c in out:
        if c.get("source"):
            src = find_clock(out, c["source"])
            c["source_signal"] = src["signal"] if src else None
    return out


def find_clock(entries: list[dict[str, Any]], key: Any) -> dict[str, Any] | None:
    if not key:
        return None
    key = str(key)
    for c in entries:
        if key in (c.get("name"), c.get("signal")):
            return c
    for c in entries:
        if key == c.get("domain"):
            return c
    return None


def derived_clocks(design: dict[str, Any]) -> list[dict[str, Any]]:
    return [c for c in clock_entries(design) if c.get("source") and c.get("divide_by")]


def reset_entries(design: dict[str, Any]) -> list[dict[str, Any]]:
    """Every declared reset (design.resets plus design.reset), each bound to its clock."""
    clocks = clock_entries(design)
    raw = [r for r in design.get("resets") or [] if isinstance(r, dict)]
    primary = design.get("reset") or {}
    if primary.get("signal") and not any(str(r.get("signal")) == str(primary["signal"])
                                         for r in raw):
        raw.insert(0, primary)
    default_cycles = int(design.get("reset_cycles") or primary.get("cycles") or 2)
    out: list[dict[str, Any]] = []
    for r in raw:
        sig = str(r.get("signal") or "")
        if not sig:
            continue
        clk = (find_clock(clocks, r.get("clock")) or find_clock(clocks, r.get("domain"))
               or (clocks[0] if clocks else None))
        out.append({
            "name": str(r.get("name") or sig),
            "signal": sig,
            "active": str(r.get("active") or "low"),
            "kind": str(r.get("kind") or "unknown"),
            "cycles": int(r.get("cycles") or default_cycles),
            "domain": str(r.get("domain") or (clk or {}).get("domain") or ""),
            "clock_signal": (clk or {}).get("signal"),
            "clock_edge": (clk or {}).get("edge", "posedge"),
            "release_after": _as_name_list(r.get("release_after")),
        })
    # Resolve release_after names (reset name or signal) to signals.
    by_key: dict[str, str] = {}
    for e in out:
        by_key.setdefault(e["name"], e["signal"])
        by_key.setdefault(e["signal"], e["signal"])
    for e in out:
        resolved = []
        for key in e["release_after"]:
            sig = by_key.get(key)
            if sig is None:
                raise FvError(f"reset {e['name']!r}: release_after names unknown reset {key!r}")
            if sig != e["signal"] and sig not in resolved:
                resolved.append(sig)
        e["release_after"] = resolved
    return out


def _as_name_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple)):
        return [str(v) for v in value if str(v)]
    return [str(value)]


def reset_release_steps(design: dict[str, Any]) -> dict[str, int]:
    """Single-clock release step of every reset (active for steps 1..N).

    A reset with ``release_after`` is released at its own edge only after its
    own ``cycles`` AND after every listed reset has been released (registered:
    one edge later than the latest prerequisite).
    """
    entries = {e["signal"]: e for e in reset_entries(design)}
    done: dict[str, int] = {}

    def visit(sig: str, stack: tuple[str, ...]) -> int:
        if sig in done:
            return done[sig]
        if sig in stack:
            raise FvError("reset release_after order has a cycle: " + " -> ".join(stack + (sig,)))
        e = entries[sig]
        steps = int(e["cycles"])
        for dep in e.get("release_after") or []:
            steps = max(steps, visit(dep, stack + (sig,)) + 1)
        done[sig] = steps
        return steps

    for sig in entries:
        visit(sig, ())
    return done


def _reset_entry_active(entry: dict[str, Any]) -> str:
    return f"!{entry['signal']}" if entry["active"] == "low" else entry["signal"]


def is_cross_domain(prop: dict[str, Any]) -> bool:
    return str(prop.get("kind") or "") == "response" and bool(
        prop.get("response_domain") or prop.get("response_clock"))


def response_target(design: dict[str, Any], prop: dict[str, Any]) -> dict[str, Any] | None:
    """Destination clock/reset of a cross-domain response (None when same-domain)."""
    if not is_cross_domain(prop):
        return None
    clocks = clock_entries(design)
    clk = (find_clock(clocks, prop.get("response_clock"))
           or find_clock(clocks, prop.get("response_domain")))
    if clk is None:
        raise FvError(f"property {prop.get('id')}: response destination "
                      f"{prop.get('response_domain') or prop.get('response_clock')!r} "
                      "is not a declared clock/domain")
    resets = reset_entries(design)
    rst = None
    if prop.get("response_reset"):
        rst = next((r for r in resets if prop["response_reset"] in (r["name"], r["signal"])), None)
    if rst is None:
        rst = next((r for r in resets if r["domain"] == clk["domain"]), None)
    if rst is None:
        rst = next((r for r in resets if r["clock_signal"] == clk["signal"]), None)
    if rst is None:
        raise FvError(f"property {prop.get('id')}: no reset is declared for the response "
                      f"domain {clk['domain']!r}")
    src_clock, _src_edge = _design_clock(design, prop)
    if src_clock == clk["signal"]:
        raise FvError(f"property {prop.get('id')}: response domain must differ from the "
                      "property's own domain")
    return {
        "domain": clk["domain"], "clock": clk["signal"], "edge": clk["edge"],
        "reset": rst["signal"], "reset_active": rst["active"],
        "reset_active_expr": _reset_entry_active(rst),
    }


def _history_valid_lines(arm: str, clock: str, edge: str) -> str:
    return (
        "  logic fv_hist_valid;\n"
        "  initial fv_hist_valid = 1'b0;\n"
        f"  always_ff @({edge} {clock}) fv_hist_valid <= ({arm});"
    )


# -- monitor modules -----------------------------------------------------------------------------

# -- spec models -----------------------------------------------------------------------------------

MODEL_FIELDS = ("when", "trigger", "expr", "response", "signal")


def resolve_models(contract: dict[str, Any], design: dict[str, Any],
                   interface: dict[str, Any]) -> list[dict[str, Any]]:
    """Contract ``models`` with widths, clock and reset resolved (contract order)."""
    from fv_contract import _param_env, resolve_model_width

    env = _param_env(interface)
    env.update({k: int(v) for k, v in (design.get("parameters") or {}).items()
                if isinstance(v, int)})
    out: list[dict[str, Any]] = []
    for m in contract.get("models") or []:
        if not isinstance(m, dict) or not m.get("name"):
            continue
        width = resolve_model_width(m.get("width"), env)
        if not isinstance(width, int) or width < 1:
            raise FvError(f"model {m.get('name')}: cannot resolve width {m.get('width')!r}")
        clock, edge = _design_clock(design, m)
        rsig, ractive, rkind = _design_reset(design, m)
        out.append({
            "name": str(m["name"]),
            "width": width,
            "clock": clock,
            "edge": edge,
            "domain": m.get("domain"),
            "reset": rsig,
            "reset_active": ractive,
            "reset_kind": rkind,
            "reset_value": str(m.get("reset_value", 0)),
            "next": str(m.get("next") or ""),
            "description": " ".join(str(m.get("description") or "").split()),
        })
    return out


def _model_pseudo_ports(models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"name": m["name"], "direction": "model", "width": m["width"],
             "dims": [f"[{m['width'] - 1}:0]"] if m["width"] > 1 else [], "signed": False}
            for m in models]


def models_used(texts: list[str], models: list[dict[str, Any]]) -> list[str]:
    """Models referenced by the texts, closed over model next-state dependencies."""
    from fv_contract import expr_identifiers

    by_name = {m["name"]: m for m in models}
    todo = [i for t in texts for i in expr_identifiers(str(t or "")) if i in by_name]
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen:
            continue
        seen.add(name)
        todo.extend(i for i in expr_identifiers(by_name[name]["next"]) if i in by_name)
    return [m["name"] for m in models if m["name"] in seen]


def _prop_texts(prop: dict[str, Any]) -> list[str]:
    return [str(prop.get(k) or "") for k in MODEL_FIELDS]


def _model_lines(names: list[str], design: dict[str, Any], interface: dict[str, Any]) -> list[str]:
    """Declarations and update logic of the named spec models.

    Every model is a register updated on each edge of its clock: reset_value
    while its reset is active (asynchronously for an async reset), else
    ``next`` over the current sampled values.  History functions inside
    ``next`` read a register sampled on every edge of the model's clock.  The
    same text is used in the native SVA checker and in every monitor.
    """
    models = [m for m in interface.get("model_defs") or [] if m["name"] in set(names)]
    if not models:
        return []
    params = design.get("parameters") or {}
    lines: list[str] = []
    for m in models:
        dims = f"[{m['width'] - 1}:0] " if m["width"] > 1 else ""
        lines.append(f"  // spec model: {m['description']}")
        lines.append(f"  logic {dims}{m['name']};")
    for m in models:
        hist = _collect_history([m["next"]], interface)
        used: set[str] = set()
        for entry in hist.values():
            entry["name"] = _unique(f"fv_mh_{m['name']}_{_sanitize_ident(entry['arg'])}", used)
            lines.append(_history_decl(entry))
        hb = _history_block(hist, m["clock"], m["edge"], None)
        if hb:
            lines.append(hb)
        rv = substitute_params(m["reset_value"], params)
        nxt = map_expr(m["next"], hist, "monitor", params)
        active = f"!{m['reset']}" if m["reset_active"] == "low" else m["reset"]
        sens = f"{m['edge']} {m['clock']}"
        if m["reset_kind"] == "async":
            sens += f" or {'negedge' if m['reset_active'] == 'low' else 'posedge'} {m['reset']}"
        lines += [
            f"  initial {m['name']} = {rv};",
            f"  always_ff @({sens}) begin",
            f"    if ({active}) {m['name']} <= {rv};",
            f"    else {m['name']} <= ({nxt});",
            "  end",
        ]
    return lines


def _model_section(props: list[dict[str, Any]], design: dict[str, Any],
                   interface: dict[str, Any]) -> list[str]:
    texts = [t for p in props for t in _prop_texts(p)]
    return _model_lines(models_used(texts, interface.get("model_defs") or []), design, interface)


def _monitor_header(name: str, interface: dict[str, Any], cover: bool,
                    oracle: bool = False) -> str:
    ports = ["  " + _port_decl(p, "input") for p in interface.get("ports") or []]
    ports.append("  input logic fv_start")
    if oracle:
        ports.append("  input logic fv_pick")
    if cover:
        ports.append("  output logic fv_cover")
    return f"module {name} (\n" + ",\n".join(ports) + "\n);"


def _common_arm_lines(design: dict[str, Any], prop: dict[str, Any] | None = None) -> str:
    reset = _reset_active_expr(design, prop)
    return (
        f"  wire fv_armed = fv_start && !({reset});\n"
        f"  wire fv_rst_armed = fv_start && ({reset});"
    )


def _history_for_prop(prop: dict[str, Any], interface: dict[str, Any]) -> dict[str, dict[str, Any]]:
    exprs = [str(prop.get(k) or "") for k in ("when", "trigger", "expr", "response")]
    history = _collect_history(exprs, interface)
    if prop.get("kind") == "stability":
        signal = str(prop.get("signal") or "").strip()
        key = _hist_key(signal)
        if key and key not in history:
            info = _signal_info(signal, interface, f"stability signal {signal}")
            used = {e["name"] for e in history.values()}
            history[key] = {
                "arg": signal,
                "dims": list(info.get("dims") or []),
                "width": int(info.get("width") or 1),
                "signed": bool(info.get("signed")),
                "name": _unique("fv_prev_" + _sanitize_ident(signal), used),
            }
    return history


def _check_block(clock: str, edge: str) -> list[str]:
    """Opening lines of the always block that holds a monitor's immediate assertion.

    A single-clock SymbiYosys/Yosys run steps once per clock edge, so a
    combinational check sees the state after each edge: what SVA samples at the
    next edge.  Under ``multiclock on`` (clk2fflogic) the solver also steps on the
    other clocks' edges and on the opposite edge of the same clock; a
    combinational check would judge those intermediate states too and report
    false failures on mixed-edge or multi-domain relations.  There the check is
    clocked on the property's own edge, which samples the pre-edge (SVA
    preponed) values.  fv_sby defines FV_MULTICLOCK for multiclock runs.
    """
    return ["`ifdef FV_MULTICLOCK", f"  always @({edge} {clock}) begin", "`else",
            "  always @* begin", "`endif"]


def _assert_monitor(prop: dict[str, Any], design: dict[str, Any], interface: dict[str, Any],
                    module: str) -> str:
    pid = str(prop["id"])
    kind = str(prop["kind"])
    clock, edge = _design_clock(design, prop)
    params = design.get("parameters") or {}
    history = _history_for_prop(prop, interface)
    uses_history = _uses_history(prop)
    act_hist = _activation_uses_history(prop)
    arm = "fv_armed" if _disable_default(prop) else "fv_start"
    lines = [
        f"// {pid}: {prop.get('title', '')}",
        f"// kind={kind} req={prop.get('req', '')}",
        _monitor_header(module, interface, False),
        *_model_section([prop], design, interface),
        _common_arm_lines(design, prop),
    ]
    for entry in history.values():
        lines.append(_history_decl(entry))
    if act_hist:
        lines.append(_history_valid_lines(arm, clock, edge))
    hist_block = _history_block(history, clock, edge, arm if uses_history else None)
    if hist_block:
        lines.append(hist_block)
    # Only the activation cycle needs a valid previous sample.
    hist_gate = " && fv_hist_valid" if act_hist else ""

    if kind == "always":
        when = str(prop.get("when") or "").strip()
        cond = arm + hist_gate
        if when:
            cond += f" && ({map_expr(when, history, 'monitor', params)})"
        expr = map_expr(str(prop["expr"]), history, "monitor", params)
        lines.extend(_check_block(clock, edge))
        lines.append(f"    if ({cond}) assert({expr});")
        lines.append("  end")

    elif kind == "reset_value":
        when = str(prop.get("when") or "").strip()
        when_cond = f" && ({map_expr(when, history, 'monitor', params)})" if when else ""
        expr = map_expr(str(prop["expr"]), history, "monitor", params)
        if _sync_reset_value(prop, design):
            # Synchronous reset: the value is due one edge after reset was
            # sampled active (SVA: fv_past_valid && $past(reset) |-> expr).
            reset = _reset_active_expr(design, prop)
            lines.append("  logic fv_rst_d1;")
            lines.append("  initial fv_rst_d1 = 1'b0;")
            lines.append(f"  always_ff @({edge} {clock}) fv_rst_d1 <= fv_start && ({reset});")
            cond = "fv_start && fv_rst_d1" + when_cond
        else:
            # Asynchronous reset: the value holds while reset is active.
            cond = "fv_rst_armed" + when_cond
        lines.extend(_check_block(clock, edge))
        lines.append(f"    if ({cond}) assert({expr});")
        lines.append("  end")

    elif kind == "next":
        trigger = _trigger_full(prop, history, "monitor", params)
        expr = map_expr(str(prop["expr"]), history, "monitor", params)
        lines.append("  logic fv_trig_d1;")
        lines.append("  initial fv_trig_d1 = 1'b0;")
        lines.append(f"  always_ff @({edge} {clock}) begin")
        lines.append(f"    fv_trig_d1 <= ({arm}){hist_gate} && ({trigger});")
        lines.append("  end")
        lines.extend(_check_block(clock, edge))
        lines.append(f"    if ({arm} && fv_trig_d1) assert({expr});")
        lines.append("  end")

    elif kind == "response":
        trigger = _trigger_full(prop, history, "monitor", params)
        response = map_expr(str(prop["response"]), history, "monitor", params)
        min_delay = int(prop.get("min_delay") or 1)
        max_delay = int(prop.get("max_delay") or 1)
        for d in range(1, max_delay + 1):
            lines.append(f"  logic fv_trig_d{d};")
            lines.append(f"  initial fv_trig_d{d} = 1'b0;")
        resp_delays = max_delay - min_delay
        for d in range(1, resp_delays + 1):
            lines.append(f"  logic fv_resp_d{d};")
            lines.append(f"  initial fv_resp_d{d} = 1'b0;")
        lines.append(f"  always_ff @({edge} {clock}) begin")
        lines.append(f"    fv_trig_d1 <= ({arm}){hist_gate} && ({trigger});")
        for d in range(2, max_delay + 1):
            lines.append(f"    fv_trig_d{d} <= fv_trig_d{d - 1} && ({arm});")
        for d in range(1, resp_delays + 1):
            src = response if d == 1 else f"fv_resp_d{d - 1}"
            lines.append(f"    fv_resp_d{d} <= ({src}) && ({arm});")
        lines.append("  end")
        response_or = [response] + [f"fv_resp_d{d}" for d in range(1, resp_delays + 1)]
        lines.extend(_check_block(clock, edge))
        lines.append(f"    if ({arm} && fv_trig_d{max_delay})")
        lines.append("      assert(" + " || ".join(f"({x})" for x in response_or) + ");")
        lines.append("  end")

    elif kind == "stability":
        trigger = _trigger_full(prop, history, "monitor", params)
        signal = str(prop["signal"]).strip()
        cycles = int(prop.get("cycles") or 1)
        hist = history[_hist_key(signal)]["name"]
        for d in range(1, cycles + 1):
            lines.append(f"  logic fv_trig_d{d};")
            lines.append(f"  initial fv_trig_d{d} = 1'b0;")
        lines.append(f"  always_ff @({edge} {clock}) begin")
        lines.append(f"    fv_trig_d1 <= ({arm}){hist_gate} && ({trigger});")
        for d in range(2, cycles + 1):
            lines.append(f"    fv_trig_d{d} <= fv_trig_d{d - 1} && ({arm});")
        lines.append("  end")
        lines.extend(_check_block(clock, edge))
        for d in range(1, cycles + 1):
            lines.append(f"    if ({arm} && fv_trig_d{d}) "
                         f"assert(({signal}) == {hist});")
        lines.append("  end")

    else:
        raise FvError(f"property {pid}: unsupported kind {kind!r}")

    lines.append("endmodule")
    lines.append("")
    return "\n".join(lines)


def _xresponse_monitor(prop: dict[str, Any], design: dict[str, Any], interface: dict[str, Any],
                       module: str) -> str:
    """Cross-domain bounded response with a nondeterministic attempt oracle.

    The free input ``fv_pick`` lets the solver choose ANY source edge whose
    trigger holds; the monitor latches the first chosen attempt and then
    counts destination edges strictly after it.  Because the choice is free,
    every attempt is covered on some trace, so one outstanding obligation per
    trace is complete (not a weakening).  A reset in either domain cancels
    the attempt (SVA: disable iff (src || dst)).
    """
    pid = str(prop["id"])
    params = design.get("parameters") or {}
    src_clock, src_edge = _design_clock(design, prop)
    target = response_target(design, prop)
    assert target is not None
    dst_clock, dst_edge = target["clock"], target["edge"]
    disable = _disable_default(prop)
    mn, mx = int(prop.get("min_delay") or 1), int(prop.get("max_delay") or 1)

    src_hist = _collect_history([str(prop.get(k) or "") for k in ("when", "trigger")], interface)
    dst_hist = _collect_history([str(prop.get("response") or "")], interface)
    used = {e["name"] for e in src_hist.values()}
    for entry in dst_hist.values():
        entry["name"] = _unique(entry["name"].replace("fv_prev_", "fv_dprev_", 1), used)
    act_hist = _activation_uses_history(prop)
    resp_hist = bool(dst_hist)

    lines = [
        f"// {pid}: {prop.get('title', '')}",
        f"// kind=response (cross-domain {src_clock} -> {dst_clock}) req={prop.get('req', '')}",
        _monitor_header(module, interface, False, oracle=True),
        *_model_section([prop], design, interface),
        f"  wire fv_src_rst = ({_reset_active_expr(design, prop)});",
        f"  wire fv_dst_rst = ({target['reset_active_expr']});",
    ]
    if disable:
        lines.append("  wire fv_armed = fv_start && !fv_src_rst && !fv_dst_rst;")
        lines.append("  wire fv_cancel_now = fv_src_rst || fv_dst_rst;")
    else:
        lines.append("  wire fv_armed = fv_start;")
        lines.append("  wire fv_cancel_now = 1'b0;")
    for entry in list(src_hist.values()) + list(dst_hist.values()):
        lines.append(_history_decl(entry))
    if act_hist:
        lines.append(_history_valid_lines("fv_armed", src_clock, src_edge))
    hb = _history_block(src_hist, src_clock, src_edge, "fv_armed")
    if hb:
        lines.append(hb)
    if resp_hist:
        lines.append("  logic fv_dhv;")
        lines.append("  initial fv_dhv = 1'b0;")
        dst_arm = "fv_start && !fv_dst_rst" if disable else "fv_start"
        lines.append(f"  always_ff @({dst_edge} {dst_clock}) fv_dhv <= {dst_arm};")
        hb = _history_block(dst_hist, dst_clock, dst_edge, dst_arm)
        if hb:
            lines.append(hb)
    trigger = map_expr(str(prop.get("trigger") or ""), src_hist, "monitor", params)
    when = str(prop.get("when") or "").strip()
    act = f"({trigger})"
    if when:
        act = f"({map_expr(when, src_hist, 'monitor', params)}) && {act}"
    if act_hist:
        act = f"fv_hist_valid && {act}"
    response = map_expr(str(prop.get("response") or ""), dst_hist, "monitor", params)
    if resp_hist:
        # Conservative: without a valid previous destination sample the
        # response does not count as seen (may report a spurious FAIL, never
        # a spurious pass).
        response = f"fv_dhv && ({response})"
    lines += [
        "  // source domain: latch the oracle-chosen attempt",
        "  logic fv_x_lat;",
        "  initial fv_x_lat = 1'b0;",
        "  logic fv_x_scancel;",
        "  initial fv_x_scancel = 1'b0;",
        f"  always_ff @({src_edge} {src_clock}) begin",
        f"    if (!fv_x_lat && fv_pick && fv_armed && {act}) fv_x_lat <= 1'b1;",
        "    if (fv_x_lat && fv_cancel_now) fv_x_scancel <= 1'b1;",
        "  end",
        "  // destination domain: count edges strictly after the attempt",
        "  logic [7:0] fv_x_n;",
        "  initial fv_x_n = 8'd0;",
        "  logic fv_x_done;",
        "  initial fv_x_done = 1'b0;",
        "  logic fv_x_fail;",
        "  initial fv_x_fail = 1'b0;",
        f"  always_ff @({dst_edge} {dst_clock}) begin",
        "    if (fv_x_lat && !fv_x_done) begin",
        "      if (fv_cancel_now || fv_x_scancel) begin",
        "        fv_x_done <= 1'b1;",
        "      end else begin",
        "        fv_x_n <= fv_x_n + 8'd1;",
        f"        if ((fv_x_n + 8'd1) >= 8'd{mn} && ({response})) begin",
        "          fv_x_done <= 1'b1;",
        f"        end else if ((fv_x_n + 8'd1) >= 8'd{mx}) begin",
        "          fv_x_fail <= 1'b1;",
        "          fv_x_done <= 1'b1;",
        "        end",
        "      end",
        "    end",
        "  end",
        "  always @* begin",
        "    if (fv_start) assert(!fv_x_fail);",
        "  end",
        "endmodule",
        "",
    ]
    return "\n".join(lines)


def _cover_monitor(prop: dict[str, Any], design: dict[str, Any], interface: dict[str, Any],
                   module: str, mode: str) -> str:
    """A cover or assumption-satisfiability monitor with an ``fv_cover`` output."""
    pid = str(prop["id"])
    clock, edge = _design_clock(design, prop)
    params = design.get("parameters") or {}
    history = _collect_history([str(prop.get(k) or "") for k in ("when", "expr")], interface)
    uses_history = _activation_uses_history(prop)
    if mode == "assume":
        arm = "fv_start" + (f" && !({_reset_active_expr(design, prop)})" if _disable_default(prop) else "")
    else:
        arm = "fv_armed" if _disable_default(prop) else "fv_start"
    lines = [
        f"// {pid}: {prop.get('title', '')}",
        f"// role={prop.get('role', '')} kind={prop.get('kind', '')} req={prop.get('req', '')}",
        _monitor_header(module, interface, True),
        *_model_section([prop], design, interface),
        _common_arm_lines(design, prop),
    ]
    for entry in history.values():
        lines.append(_history_decl(entry))
    if uses_history:
        lines.append(_history_valid_lines(arm, clock, edge))
    hist_block = _history_block(history, clock, edge, arm if uses_history else None)
    if hist_block:
        lines.append(hist_block)
    when = str(prop.get("when") or "").strip()
    expr = map_expr(str(prop["expr"]), history, "monitor", params)
    cond = [f"({arm})"]
    if uses_history:
        cond.append("(fv_hist_valid)")
    if when:
        cond.append(f"({map_expr(when, history, 'monitor', params)})")
    cond.append(f"({expr})")
    window = int(prop.get("window") or 0) if mode != "assume" else 0
    if window:
        # Delay line as in the assertion monitors: a reset inside the window
        # cancels the attempt (disable iff), so each stage is re-armed.
        for d in range(1, window + 1):
            lines.append(f"  logic fv_cov_d{d};")
            lines.append(f"  initial fv_cov_d{d} = 1'b0;")
        lines.append(f"  always_ff @({edge} {clock}) begin")
        lines.append("    fv_cov_d1 <= " + " && ".join(cond) + ";")
        for d in range(2, window + 1):
            lines.append(f"    fv_cov_d{d} <= fv_cov_d{d - 1} && ({arm});")
        lines.append("  end")
        lines.append(f"  assign fv_cover = ({arm}) && fv_cov_d{window};")
    else:
        lines.append("  assign fv_cover = " + " && ".join(cond) + ";")
    lines.append("endmodule")
    lines.append("")
    return "\n".join(lines)


def _assumption_monitor(assumptions: list[dict[str, Any]], design: dict[str, Any],
                        interface: dict[str, Any]) -> str:
    params = design.get("parameters") or {}
    # Group assumptions by clock domain for history sampling.
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for p in assumptions:
        clk, edge = _design_clock(design, p)
        key = (clk, edge)
        g = groups.setdefault(key, {"clock": clk, "edge": edge, "props": [], "exprs": []})
        g["props"].append(p)
        g["exprs"].extend([str(p.get("when") or ""), str(p.get("expr") or "")])
    lines = [
        "// Environment assumptions of the formal contract.",
        _monitor_header("fv_assume_all", interface, False),
        *_model_section(assumptions, design, interface),
        _common_arm_lines(design, None),
    ]
    # per-group history
    group_hist: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for key, g in groups.items():
        hist = _collect_history(g["exprs"], interface)
        group_hist[key] = hist
        for entry in hist.values():
            lines.append(_history_decl(entry))
    # Each clock domain's assumptions start at that domain's own first edge. With one
    # clock this is fv_start; with several, fv_start follows one clock only, and a
    # domain leaving reset earlier would run unconstrained until that clock ticked.
    per_domain = len(groups) > 1 or is_multiclock(design)
    for key, g in groups.items():
        g["start"] = "fv_start"
        if per_domain:
            tag = _clock_tag(g["clock"], g["edge"])
            g["start"] = f"fv_dst_{tag}"
            lines += [f"  logic fv_dst_{tag};",
                      f"  initial fv_dst_{tag} = 1'b0;",
                      f"  always_ff @({g['edge']} {g['clock']}) fv_dst_{tag} <= 1'b1;"]
    # History registers sample every edge; a reference is only *used* when the
    # previous sample is valid, i.e. there was a previous armed edge.
    for key, g in groups.items():
        hb = _history_block(group_hist[key], g["clock"], g["edge"], g["start"])
        if hb:
            lines.append(hb)
        g["hist"] = group_hist[key]
    gate_lines: list[str] = []
    check_lines: list[str] = []
    for key, g in groups.items():
        hist = g["hist"]
        for p in g["props"]:
            pid = str(p["id"])
            arm = g["start"]
            if _disable_default(p):
                arm += f" && !({_reset_active_expr(design, p)})"
            when = str(p.get("when") or "").strip()
            cond = f"({arm})"
            if _activation_uses_history(p):
                hv = "fv_hv_" + _sanitize_ident(pid)
                gate_lines.append(f"  logic {hv};")
                gate_lines.append(f"  initial {hv} = 1'b0;")
                # An assumption is enforced from the first cycle after reset: its history
                # only needs a previous sample (taken during reset is fine, the inputs are
                # sampled every edge). Requiring that sample to lie outside reset left the
                # first post-reset cycle unconstrained (e.g. an APB ACCESS without SETUP).
                gate_lines.append(f"  always_ff @({g['edge']} {g['clock']}) {hv} <= {g['start']};")
                cond += f" && {hv}"
            if when:
                cond += f" && ({map_expr(when, hist, 'monitor', params)})"
            expr = map_expr(str(p["expr"]), hist, "monitor", params)
            check_lines.append(f"    // {pid}")
            check_lines.append(f"    if ({cond}) assume({expr});")
    lines.extend(gate_lines)
    lines.append("  always @* begin")
    lines.extend(check_lines)
    lines.append("  end")
    lines.append("endmodule")
    lines.append("")
    return "\n".join(lines)


# -- wrappers and SVA checker --------------------------------------------------------------------

def _param_override(design: dict[str, Any]) -> str:
    params = design.get("parameters") or {}
    if not params:
        return ""
    pairs = ", ".join(f".{name}({int(value)})" for name, value in params.items())
    return f" #({pairs})"


def _wrapper(prop: dict[str, Any], design: dict[str, Any], interface: dict[str, Any],
             top_module: str, monitor_module: str, has_assumptions: bool,
             cover: bool) -> str:
    lines = [
        f"// Wrapper for {prop['id']}: {prop.get('title', '')}",
        f"module {top_module} (",
    ]
    ports: list[str] = []
    for p in interface.get("ports") or []:
        if p.get("direction") == "input":
            ports.append("  " + _port_decl(p, "input"))
    ports.append("  input logic fv_start")
    oracle = is_cross_domain(prop)
    if oracle:
        ports.append("  input logic fv_pick")
    if cover:
        ports.append("  output logic fv_cover")
    lines.append(",\n".join(ports))
    lines.append(");")
    for p in interface.get("ports") or []:
        if p.get("direction") != "input":
            lines.append("  " + _wire_decl(p))
    conns = ", ".join(f".{p['name']}({p['name']})" for p in interface.get("ports") or [])
    lines.append(f"  (* keep *) {design['top']}{_param_override(design)} u_dut ({conns});")
    if has_assumptions:
        aconns = ", ".join(
            [f".{p['name']}({p['name']})" for p in interface.get("ports") or []]
            + [".fv_start(fv_start)"]
        )
        lines.append(f"  (* keep *) fv_assume_all u_assume ({aconns});")
    mconns = ", ".join(
        [f".{p['name']}({p['name']})" for p in interface.get("ports") or []]
        + [".fv_start(fv_start)"]
        + ([".fv_pick(fv_pick)"] if oracle else [])
        + ([".fv_cover(fv_cover)"] if cover else [])
    )
    lines.append(f"  (* keep *) {monitor_module} u_mon ({mconns});")
    lines.append("endmodule")
    lines.append("")
    return "\n".join(lines)


def _sva_body(prop: dict[str, Any], design: dict[str, Any]) -> list[str]:
    kind = str(prop["kind"])
    params = design.get("parameters") or {}

    def _expr(field: str) -> str:
        return map_expr(str(prop[field]).strip(), {}, "sva", params)

    guards: list[str] = []
    history = _sva_history_guard(prop, design)
    if history:
        guards.append(history)
    if kind == "reset_value":
        if _sync_reset_value(prop, design):
            clock, edge = _design_clock(design, prop)
            guards.append(_past_valid_name(clock, edge))
            guards.append(f"$past({_reset_active_expr(design, prop)})")
        else:
            guards.append(_reset_active_expr(design, prop))
    if str(prop.get("when") or "").strip():
        guards.append(_expr("when"))
    if kind in ("next", "response", "stability"):
        guards.append(_expr("trigger"))
    if kind == "cover":
        guards.append(_expr("expr"))

    antecedent = " && ".join(f"({term})" for term in guards)
    if kind == "cover":
        cond = antecedent if antecedent else _expr("expr")
        window = int(prop.get("window") or 0)
        # An activation cover of a multi-cycle assertion: the trigger must leave room
        # for the whole attempt inside the bound (a cover is strong: it needs the
        # trace to run `window` more cycles).
        if not window:
            return [cond]
        seq = cond if len(guards) == 1 else f"({cond})"
        return [f"{seq} ##{window} 1'b1"]

    if kind in ("always", "reset_value", "next"):
        consequent = f"({_expr('expr')})"
    elif kind == "response" and is_cross_domain(prop):
        # Destination edges are counted strictly after the source trigger
        # edge: |=> moves to the first destination tick after it (n = 1).
        target = response_target(design, prop)
        start, end = int(prop["min_delay"]) - 1, int(prop["max_delay"]) - 1
        delay = f"##{start}" if start == end else f"##[{start}:{end}]"
        consequent = (f"@({target['edge']} {target['clock']}) {delay} "
                      f"({_expr('response')})")
        if not antecedent:
            antecedent = "1'b1"
        return [antecedent, f"  |=> {consequent}"]
    elif kind == "response":
        start, end = int(prop["min_delay"]), int(prop["max_delay"])
        delay = f"##{start}" if start == end else f"##[{start}:{end}]"
        consequent = f"{delay} ({_expr('response')})"
    elif kind == "stability":
        cycles = int(prop.get("cycles") or 1)
        consequent = f"$stable({str(prop['signal']).strip()})"
        if cycles > 1:
            consequent += f"[*{cycles}]"
    else:
        raise FvError(f"property {prop.get('id')}: unsupported kind {kind!r}")

    if not antecedent:
        return [consequent]
    implication = "|=>" if kind in ("next", "stability") else "|->"
    return [antecedent, f"  {implication} {consequent}"]


def bind_command(design: dict[str, Any], interface: dict[str, Any],
                 context: dict[str, Any] | None = None) -> str:
    """The bind of the portable checker: into the top, or into the context module."""
    if context and context.get("context_module"):
        from fv_context import bind_line
        return bind_line(context, [p["name"] for p in interface.get("ports") or []])
    return f"bind {design['top']} fv_sva_checker fv_bind (.*);"


def _sva_checker(props: list[dict[str, Any]], design: dict[str, Any],
                 interface: dict[str, Any], context: dict[str, Any] | None = None) -> str:
    if context and context.get("context_module"):
        how = [f"// {context.get('module')} has no clock (or reset) of its own: the checker is bound into "
               f"{context['context_module']},",
               f"// which instantiates it as {context.get('relative_instance')}, and samples on "
               f"{context.get('clock_port')} of {context['context_module']}.",
               "// Its ports are read through hierarchical references (bind at the end of the file)."]
    else:
        how = ["// Bind this checker to the DUT compiled with the same parameters as the contract."]
    lines = [
        "// Generated by formal-sva/fv_render.py -- standard SVA for commercial tools.",
        *how,
        "module fv_sva_checker (",
        ",\n".join("  " + _port_decl(p, "input") for p in interface.get("ports") or []),
        ");",
        "",
    ]
    # Explicit first-tick guards ($past(1'b1) is 1 on the first tick by the LRM).
    past_valid: list[tuple[str, str]] = []
    for prop in props:
        if _needs_past_valid(prop, design):
            key = _design_clock(design, prop)
            if key not in past_valid:
                past_valid.append(key)
    for clock, edge in past_valid:
        name = _past_valid_name(clock, edge)
        lines.append(f"  logic {name};")
        lines.append(f"  initial {name} = 1'b0;")
        lines.append(f"  always @({edge} {clock}) {name} <= 1'b1;")
        lines.append("")
    model_names = [m["name"] for m in interface.get("model_defs") or []]
    if model_names:
        lines.extend(_model_lines(model_names, design, interface))
        lines.append("")
    used: set[str] = set()
    # Assumptions first so a reader sees the environment rules before the checks.
    for prop in sorted(props, key=lambda p: p.get("role") != "assume"):
        pid = str(prop["id"])
        role = str(prop.get("role") or "assert")
        label = _unique("fv_" + _sanitize_ident(pid), used)
        clock, edge = _design_clock(design, prop)
        sampling = f"@({edge} {clock})"
        if _disable_default(prop):
            target = response_target(design, prop)
            if target:
                sampling += (f" disable iff (({_reset_active_expr(design, prop)}) || "
                             f"({target['reset_active_expr']}))")
            else:
                sampling += f" disable iff ({_reset_active_expr(design, prop)})"
        comment =f"{pid} [{prop.get('req', '')}] {prop.get('title', '')}".strip()
        lines.append("  // " + " ".join(comment.split()))
        lines.append(f"  {label}: {role} property (")
        lines.append(f"    {sampling}")
        lines.extend(f"    {line}" for line in _sva_body(prop, design))
        if role == "assert":
            # The action block reports in simulation; a formal failure is a failure at any
            # severity. The task follows the property's severity.
            message = json.dumps(f"formal-sva: {pid} failed")
            task = {"warning": "$warning", "info": "$info"}.get(str(prop.get("severity") or ""),
                                                                 "$error")
            lines.append(f"  ) else {task}({message});")
        else:
            lines.append("  );")
        lines.append("")
    lines.append("endmodule")
    lines.append("")
    lines.append(bind_command(design, interface, context))
    lines.append("")
    return "\n".join(lines)


# -- top-level render ----------------------------------------------------------------------------

def _old_generated(gen_dir: Path, root: Path) -> list[Path]:
    manifest_path = gen_dir / "fv_manifest.json"
    if not manifest_path.is_file():
        return []
    try:
        old = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return []
    out: list[Path] = []
    for raw in old.get("generated_files") or []:
        p = Path(raw)
        if not p.is_absolute():
            p = (root / raw).resolve()
        out.append(p)
    return out


def _cleanup_paths(paths: list[Path], keep: set[Path]) -> list[str]:
    removed: list[str] = []
    for p in paths:
        if p.is_file() and p.resolve() not in keep:
            try:
                p.unlink()
                removed.append(str(p))
            except OSError:
                pass
    return removed


def activation_window(prop: dict[str, Any]) -> int:
    """Clock cycles an assertion attempt needs after its trigger before it can fail.

    A bounded pass is evidence only if some attempt was checked to its end inside
    the bound: a trigger in the last `window` steps arms an attempt the bound cuts
    off (assertions are weak, so the cut-off attempt cannot fail). The activation
    cover therefore asks for a trigger at least `window` cycles before the bound.
    Cross-domain responses count destination edges, which have no fixed length in
    source cycles: their activation is the trigger alone.
    """
    if str(prop.get("role") or "") != "assert" or is_cross_domain(prop):
        return 0
    kind = str(prop.get("kind") or "")
    if kind == "next":
        return 1
    if kind == "response":
        return int(prop.get("max_delay") or 1)
    if kind == "stability":
        return int(prop.get("cycles") or 1)
    return 0


def activation_parts(prop: dict[str, Any], design: dict[str, Any]) -> tuple[str, str] | None:
    """(when, expr) of the activation cover for an assertion, or None.

    ``next``/``response``/``stability``: trigger qualified by ``when``;
    ``always``: ``when``; ``reset_value``: ``when`` while reset is active.
    """
    if str(prop.get("role") or "") != "assert":
        return None
    kind = str(prop.get("kind") or "")
    when = str(prop.get("when") or "").strip()
    trigger = str(prop.get("trigger") or "").strip()
    if kind in ("next", "response", "stability"):
        if not trigger:
            return None
        return when, trigger
    if kind == "always":
        return ("", when) if when else None
    if kind == "reset_value":
        return (_reset_active_expr(design, prop), when) if when else None
    return None


def activation_covers(props: list[dict[str, Any]], design: dict[str, Any],
                      ports: dict[str, dict[str, Any]] | None = None
                      ) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Auxiliary non-vacuity covers, and assert-id -> existing cover id matches.

    An assertion whose activation is already stated by a cover (an explicit one, or the
    auto cover of an earlier assertion with the same trigger) reuses that cover, so each
    distinct activation is covered once. Covers are compared by meaning: clock, reset
    handling and an equivalent condition (fv_equiv), not by text.
    """
    from fv_equiv import claim as _claim

    dclk = str((design.get("clock") or {}).get("signal") or "") or None
    drst = str((design.get("reset") or {}).get("signal") or "") or None
    known: list[tuple[Any, dict[str, Any]]] = []     # (claim, cover)
    for p in props:
        if p.get("role") == "cover":
            c = _claim(p, ports, dclk, drst)
            if c is not None:
                known.append((c, p))
    used_ids = {str(p.get("id")) for p in props}
    aux: list[dict[str, Any]] = []
    matched: dict[str, str] = {}
    for p in props:
        parts = activation_parts(p, design)
        if parts is None:
            continue
        when, expr = parts
        pid = str(p.get("id"))
        cover: dict[str, Any] = {
            "id": "",
            "req": p.get("req"),
            "feature": p.get("feature"),
            "title": f"auto activation witness for {pid}",
            "kind": "cover",
            "role": "cover",
            "expr": expr,
            "severity": "error",
            "auto": True,
            "activates": pid,
            "evidence": p.get("evidence"),
            "tags": ["auto_activation"],
        }
        if when:
            cover["when"] = when
        for key in ("clock", "reset", "domain", "depth"):
            if p.get(key) is not None:
                cover[key] = p.get(key)
        # Same reset handling as the assertion (reset_value never disables).
        cover["disable_reset"] = _disable_default(p)
        window = activation_window(p)
        if window:
            cover["window"] = window
            cover["title"] = (f"auto activation witness for {pid} (trigger at least {window} "
                              f"cycle{'s' if window > 1 else ''} before the bound)")
        c = _claim(cover, ports, dclk, drst)
        # An auto cover is shared only at the same depth; an explicit cover at any depth.
        hit = next((q for cq, q in known if c is not None and cq.same(c)
                    and (not q.get("auto") or q.get("depth") == cover.get("depth"))), None)
        if hit is not None:
            matched[pid] = str(hit.get("id"))
            if hit.get("auto"):
                head, sep, tail = hit["title"].partition(" (trigger at least")
                hit["title"] = f"{head}, {pid}" + (sep + tail if sep else "")
            continue
        base = pid[4:] if pid.upper().startswith("PRP-") else pid
        cid = "ACT-" + base
        i = 2
        while cid in used_ids:
            cid = f"ACT-{base}-{i}"
            i += 1
        used_ids.add(cid)
        cover["id"] = cid
        aux.append(cover)
        if c is not None:
            known.append((c, cover))
    return aux, matched


def render(manifest: dict[str, Any], contract_path: Path | None = None,
           depth_override: int | None = None, quiet: bool = False) -> dict[str, Any]:
    validation, contract, bundle, interface = validate_design(manifest, contract_path)
    if not validation.ok:
        raise FvError(
            "contract validation failed; fix the errors before rendering:\n"
            + "\n".join(f"  ERROR {e}" for e in validation.errors)
        )
    _check_interface(interface)
    root = project_root(manifest)
    paths = {k: Path(v) for k, v in manifest["_paths"].items()}
    gen_dir = paths["sva"] / "generated"
    gen_dir.mkdir(parents=True, exist_ok=True)
    old_generated = _old_generated(gen_dir, root)

    design = contract.get("design") or {}
    clock, edge = _design_clock(design)
    reset_signal, reset_active, reset_kind = _design_reset(design)
    reset_cycles = int((design.get("reset") or {}).get("cycles") or
                       (manifest.get("_formal") or {}).get("reset_cycles") or 2)
    if reset_cycles < 2:
        raise FvError(
            f"reset_cycles={reset_cycles} is too small; the monitor arms after two "
            "reset cycles so that synchronous resets have taken effect"
        )
    if reset_signal not in {p["name"] for p in interface["ports"]}:
        raise FvError(f"reset signal {reset_signal!r} is not a top-level port")
    if clock not in {p["name"] for p in interface["ports"]}:
        raise FvError(f"clock signal {clock!r} is not a top-level port")
    for name in (clock, reset_signal):
        port = next(p for p in interface["ports"] if p["name"] == name)
        if int(port.get("width") or 1) != 1:
            raise FvError(f"{name!r} must be a 1-bit port")

    formal = manifest.get("_formal") or {}
    default_depth = int(depth_override or formal.get("depth") or 12)
    reset_plan = reset_plan_mode(contract.get("scope") or {})
    model_defs = resolve_models(contract, design, interface)
    if model_defs:
        interface = {**interface, "models": _model_pseudo_ports(model_defs),
                     "model_defs": model_defs}
    contract_props = list(contract.get("properties") or [])
    ports = {str(q.get("name")): q for q in interface.get("ports") or [] if isinstance(q, dict)}
    aux_covers, activated_by = activation_covers(contract_props, design, ports)
    props = contract_props + aux_covers
    assumptions = [p for p in props if p.get("role") == "assume"]
    has_assumptions = bool(assumptions)

    used_files: set[str] = set()
    prop_entries: list[dict[str, Any]] = []
    generated: list[Path] = []

    assumptions_file: Path | None = None
    if has_assumptions:
        assumptions_file = gen_dir / "fv_assumptions.sv"
        write_text(assumptions_file, _assumption_monitor(assumptions, design, interface))
        generated.append(assumptions_file)

    # The standard SVA file is independent of the Yosys harness.
    sva_file = gen_dir / "fv_sva_checker.sv"
    context = manifest.get("context") if isinstance(manifest.get("context"), dict) else None
    write_text(sva_file, _sva_checker(props, design, interface, context))
    generated.append(sva_file)

    src = source_files(manifest)
    dut_sources = [str(p.resolve()) for p in src["sources"]]
    include_dirs = [str(p.resolve()) for p in src["include_dirs"]]
    defines = list(src["defines"])

    for prop in props:
        pid = str(prop["id"])
        file_san = _unique(_sanitize_ident(pid), used_files)
        kind = str(prop["kind"])
        role = str(prop["role"])
        cover = role in ("cover", "assume")
        monitor_module = f"fv_mon_{file_san}"
        top_module = f"fv_top_{file_san}"

        if role == "assume":
            monitor_module = f"fv_cov_{file_san}"
            monitor_code = _cover_monitor(prop, design, interface, monitor_module, "assume")
        elif role == "cover":
            monitor_module = f"fv_cov_{file_san}"
            monitor_code = _cover_monitor(prop, design, interface, monitor_module, "cover")
        elif is_cross_domain(prop):
            monitor_code = _xresponse_monitor(prop, design, interface, monitor_module)
        else:
            monitor_code = _assert_monitor(prop, design, interface, monitor_module)

        monitor_file = gen_dir / f"fv_{file_san}_monitor.sv"
        top_file = gen_dir / f"fv_{file_san}_top.sv"
        write_text(monitor_file, monitor_code)
        write_text(top_file, _wrapper(prop, design, interface, top_module, monitor_module,
                                      has_assumptions, cover))
        generated.extend([monitor_file, top_file])

        depth = int(prop.get("depth") or default_depth)
        prop_reset_cycles = _reset_cycles(design, prop)
        problem = depth_error(prop, depth, prop_reset_cycles)
        if problem:
            raise FvError(problem + "; use --depth or set formal.depth")

        if role in ("cover", "assume"):
            mode = "cover" if role == "cover" else "assume"
            skip = 0
            induction = False
        else:
            mode = "assert"
            if kind == "response":
                skip = int(prop.get("max_delay") or 1)
            elif kind == "stability":
                skip = int(prop.get("cycles") or 1)
            else:
                skip = 1
            induction = bool(formal.get("induction", True)) and kind != "reset_value"

        prop_clock, prop_edge = _design_clock(design, prop)
        prop_reset_signal, prop_reset_active, prop_reset_kind = _design_reset(design, prop)
        prop_entries.append({
            "id": pid,
            "file_san": file_san,
            "req": prop.get("req"),
            "feature": prop.get("feature"),
            "kind": kind,
            "role": role,
            "title": prop.get("title"),
            "severity": prop.get("severity") or ("info" if role in ("cover", "assume") else "error"),
            "mode": mode,
            "top": top_module,
            "monitor": monitor_module,
            "monitor_file": rel_to(root, monitor_file),
            "top_file": rel_to(root, top_file),
            "depth": depth,
            "clock": prop.get("clock"),
            "reset": prop.get("reset"),
            "domain": prop.get("domain"),
            "clock_signal": prop_clock,
            "clock_edge": prop_edge,
            "reset_signal": prop_reset_signal,
            "reset_active": prop_reset_active,
            "reset_kind": prop_reset_kind,
            "reset_cycles": prop_reset_cycles,
            "skip": skip,
            "induction": induction,
            "cover_signal": "fv_cover" if cover else None,
            "tags": list(prop.get("tags") or []),
            "evidence": prop.get("evidence"),
            "min_depth": min_depth(prop, prop_reset_cycles),
            "window": int(prop.get("window") or 0) if role == "cover" else activation_window(prop),
            "disable_reset": _disable_default(prop),
            "models_used": models_used(_prop_texts(prop), model_defs),
        })
        target = response_target(design, prop)
        if target:
            prop_entries[-1].update({
                "response_domain": prop.get("response_domain"),
                "response_clock": prop.get("response_clock"),
                "response_reset": prop.get("response_reset"),
                "response_target": {k: target[k] for k in
                                    ("domain", "clock", "edge", "reset", "reset_active")},
                "oracle_inputs": ["fv_pick"],
            })
        if prop.get("auto"):
            prop_entries[-1]["auto"] = True
            prop_entries[-1]["activates"] = prop.get("activates")
        if pid in activated_by:
            prop_entries[-1]["activated_by"] = activated_by[pid]
        elif role == "assert" and any(c.get("activates") == pid for c in aux_covers):
            prop_entries[-1]["activated_by"] = next(
                c["id"] for c in aux_covers if c.get("activates") == pid)

    # Standard SVA path and bind command.
    contract_used = Path(contract_path) if contract_path else paths["contract"]
    harness_path = gen_dir / "fv_manifest.json"
    harness = {
        "schema_version": RENDER_SCHEMA_VERSION,
        "generated_by": "formal-sva/fv_render.py",
        "design": {
            "name": design.get("name"),
            "top": design.get("top"),
            "clock": {"signal": clock, "edge": edge},
            "reset": {"signal": reset_signal, "active": reset_active, "kind": reset_kind,
                      "cycles": reset_cycles},
            "clocks": design.get("clocks") or [],
            "resets": design.get("resets") or [],
            "clock_entries": clock_entries(design),
            "reset_entries": reset_entries(design),
            "models": model_defs,
            "derived_clocks": derived_clocks(design),
            "domains": design.get("domains") or [],
            "parameters": design.get("parameters") or {},
            "reset_cycles": reset_cycles,
            "inputs": [p["name"] for p in interface.get("ports") or []
                       if p.get("direction") == "input"],
            "outputs": [p["name"] for p in interface.get("ports") or []
                        if p.get("direction") != "input"],
        },
        "interface": {
            "top": interface.get("top"),
            "ports": interface.get("ports") or [],
            "parameters": interface.get("parameters") or {},
        },
        "formal": {
            "backend": formal.get("backend") or "q3aformal",
            "depth": default_depth,
            "timeout_s": int(formal.get("timeout_s") or 300),
            "jobs": int(formal.get("jobs") or 1),
            "induction": bool(formal.get("induction", True)),
            "reset_cycles": reset_cycles,
            "memory_map": bool(formal.get("memory_map", True)),
            "reset_plan": reset_plan,
            "multiclock": is_multiclock(design),
        },
        "start_signal": "fv_start",
        "files": {
            "dut": dut_sources,
            "include_dirs": include_dirs,
            "defines": defines,
            "assumptions": rel_to(root, assumptions_file) if assumptions_file else None,
            "sva_checker": rel_to(root, sva_file),
            "bind": bind_command(design, interface, context),
            **({"context": context} if context else {}),
        },
        "contract": {
            "path": rel_to(root, contract_used),
            "sha256": sha256_file(contract_used),
        },
        "bundle": {
            "path": rel_to(root, Path(manifest["_paths"]["bundle"])),
            "sha256": sha256_file(Path(manifest["_paths"]["bundle"])),
        },
        "properties": prop_entries,
        "generated_files": [rel_to(root, p) for p in generated],
    }
    write_json(harness_path, harness)
    generated.append(harness_path)
    # Clean only files that the previous run generated.
    removed = _cleanup_paths(old_generated, {p.resolve() for p in generated})

    if not quiet:
        print(f"rendered: {rel_to(root, gen_dir)}")
        print(f"  standard SVA: {rel_to(root, sva_file)}")
        if assumptions_file:
            print(f"  assumptions:  {rel_to(root, assumptions_file)}")
        print(f"  harness:      {rel_to(root, harness_path)}")
        print(f"  {len(prop_entries)} property harness(es)")
        for p in prop_entries:
            print(f"    {p['id']:<24} {p['role']:<7} {p['kind']:<12} "
                  f"{p['mode']:<7} depth={p['depth']} top={p['top']}")
        if removed:
            print(f"  removed {len(removed)} stale generated file(s)")
    return harness


if __name__ == "__main__":
    import argparse
    from fv_common import load_manifest

    ap = argparse.ArgumentParser(description="render standard SVA and Yosys monitors")
    ap.add_argument("--design", required=True)
    ap.add_argument("--contract")
    ap.add_argument("--depth", type=int)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    m = load_manifest(args.design)
    h = render(m, Path(args.contract) if args.contract else None, args.depth)
    if args.json:
        print(json.dumps(h, indent=2))
