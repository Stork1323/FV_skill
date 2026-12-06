"""Targets checked inside a clocked parent (context targets).

A module with no clock (a decoder, a forwarding/hazard unit, a load/store aligner) has no
cycle of its own: its inputs change when the registers around it change, so its
properties have to be sampled on the clock of the module that instantiates it.  The same
holds for a module without its own reset port.  formal-sva checks such a module M inside
a clocked ancestor P (the *context*):

* ``resolve`` finds the instance of M under the design top, the context module P (the
  nearest ancestor that has a clock, or ``context.module``), and the clock of P that
  drives the registers connected to M: the registers in the fan-in of M's inputs, in the
  fan-out of M's outputs and inside M (the *corresponding* clock).  If P has several
  clocks and M touches more than one, the target must name the one its properties sample
  on.  The reset is the reset of those registers.  It reads the elaborated hierarchy and
  the structural register graph of P (``fv_domains``), and nothing in it is specific to
  one design;
* ``write_harness`` writes, under the target's build folder, a renamed copy of P (and of
  every module between P and M) that exports M's ports as extra outputs
  (``fv_probe_<port>``), and a harness top ``fv_ctx_<target>`` whose inputs are P's inputs
  and whose outputs are M's ports.  The user's RTL is never edited;
* the target's engine project elaborates the harness, so every backend runs unchanged:
  properties read M's ports (and P's inputs), sampled on P's clock, under P's reset;
* ``bind_line`` gives the portable SVA file a bind into P with hierarchical references to
  M's ports, the usual form for simulators and commercial formal tools.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from pathlib import Path
from typing import Any

from fv_common import FvError, read_json, source_files, write_json, write_text

PROBE = "fv_probe_"
CONTEXT_KEYS = {"module", "instance"}
CONTEXT_SCHEMA = 1
_ID = r"[A-Za-z_][A-Za-z0-9_$]*"


class ContextError(FvError):
    """A target that cannot be placed in a clocked context (user-facing message)."""


# -- target classification --------------------------------------------------------------------

def is_context_target(t: dict[str, Any]) -> bool:
    """A target with a ``context`` object, or with neither ``clock`` nor ``reset``."""
    ctx = t.get("context")
    if isinstance(ctx, dict):
        return True
    return ctx is None and not t.get("clock") and not t.get("reset")


def harness_module(tid: str) -> str:
    return f"fv_ctx_{tid}"


def copy_module(module: str, tid: str) -> str:
    return f"{module}__fv_{tid}"


# -- source text helpers ----------------------------------------------------------------------

def blank(text: str) -> str:
    """Comments and string literals replaced by spaces (same length, newlines kept)."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"' and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            for k in range(i + 1, min(j, n)):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 1
        elif text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def _close(clean: str, i: int) -> int:
    """Index of the bracket that closes ``clean[i]``."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    for k in range(i, len(clean)):
        c = clean[k]
        if c in pairs:
            stack.append(pairs[c])
        elif c in ")]}":
            if not stack or stack.pop() != c:
                return -1
            if not stack:
                return k
    return -1


def _open(clean: str, i: int) -> int:
    """Index of the bracket that opens the one closing at ``clean[i]``."""
    pairs = {")": "(", "]": "[", "}": "{"}
    stack: list[str] = []
    for k in range(i, -1, -1):
        c = clean[k]
        if c in pairs:
            stack.append(pairs[c])
        elif c in "([{":
            if not stack or stack.pop() != c:
                return -1
            if not stack:
                return k
    return -1


def _skip_ws(clean: str, i: int) -> int:
    while i < len(clean) and clean[i].isspace():
        i += 1
    return i


def _skip_ws_back(clean: str, i: int) -> int:
    while i >= 0 and clean[i].isspace():
        i -= 1
    return i


def _split_top(text: str) -> list[tuple[int, int]]:
    """Top-level comma-separated spans of ``text``."""
    spans, depth, start = [], 0, 0
    for k, c in enumerate(text):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            spans.append((start, k))
            start = k + 1
    spans.append((start, len(text)))
    return spans


def find_module(clean: str, name: str) -> dict[str, int] | None:
    """Positions of ``module name``: start, name span, header parts and ``endmodule``."""
    m = re.search(r"\b(?:module|macromodule)\s+(?:(?:automatic|static)\s+)?(" + re.escape(name) + r")\b",
                  clean)
    if not m:
        return None
    pos: dict[str, int] = {"start": m.start(), "name_start": m.start(1), "name_end": m.end(1)}
    i = m.end(1)
    while True:
        i = _skip_ws(clean, i)
        if i >= len(clean):
            return None
        if re.match(r"import\b", clean[i:i + 7]):
            j = clean.find(";", i)
            if j < 0:
                return None
            i = j + 1
            continue
        if clean[i] == "#":
            k = _skip_ws(clean, i + 1)
            if k >= len(clean) or clean[k] != "(":
                return None
            close = _close(clean, k)
            if close < 0:
                return None
            pos["params_open"], pos["params_close"] = k, close
            i = close + 1
            continue
        if clean[i] == "(":
            close = _close(clean, i)
            if close < 0:
                return None
            pos["ports_open"], pos["ports_close"] = i, close
            i = close + 1
            continue
        if clean[i] == ";":
            pos["semi"] = i
            break
        return None
    e = re.compile(r"\bendmodule\b").search(clean, pos["semi"])
    if not e:
        return None
    pos["end"] = e.start()
    pos["end_after"] = e.end()
    return pos


def _ansi(clean: str, pos: dict[str, int]) -> bool:
    if "ports_open" not in pos:
        return True
    body = clean[pos["ports_open"] + 1:pos["ports_close"]]
    if not body.strip():
        return True
    items = [body[a:b].strip() for a, b in _split_top(body)]
    return not all(re.fullmatch(_ID, x) for x in items)


def find_instance(clean: str, lo: int, hi: int, child_type: str, local: str) -> dict[str, int]:
    """The instance statement of ``local`` (``[gen_label.]*inst``) of ``child_type``."""
    parts = local.split(".")
    if any("[" in p for p in parts):
        raise ContextError(f"instance {local!r} is inside a generate loop or an instance array; "
                           "a context target needs a single, unindexed instance")
    inst, labels = parts[-1], parts[:-1]
    cands: list[dict[str, int]] = []
    for m in re.finditer(r"\b" + re.escape(inst) + r"\b", clean[lo:hi]):
        at = lo + m.start()
        k = _skip_ws(clean, lo + m.end())
        if k >= hi or clean[k] != "(":
            continue
        b = _skip_ws_back(clean, at - 1)
        if b >= 0 and clean[b] == ")":
            ob = _open(clean, b)
            if ob < 0:
                continue
            b = _skip_ws_back(clean, ob - 1)
            if b < 0 or clean[b] != "#":
                continue
            b = _skip_ws_back(clean, b - 1)
        e = b + 1
        s = e
        while s > 0 and re.match(r"[A-Za-z0-9_$]", clean[s - 1]):
            s -= 1
        if clean[s:e] != child_type:
            continue
        close = _close(clean, k)
        if close < 0:
            continue
        j = _skip_ws(clean, close + 1)
        if j >= hi or clean[j] != ";":
            continue
        cands.append({"type_start": s, "type_end": e, "conn_open": k, "conn_close": close, "stmt_end": j})
    if len(cands) > 1 and labels:
        # Generate branches may instantiate the same name: keep the one right after the
        # innermost generate label of the path.
        lab = [lo + m.end() for m in re.finditer(r"\bbegin\s*:\s*" + re.escape(labels[-1]) + r"\b",
                                                  clean[lo:hi])]
        scored = [(min(c["type_start"] - a for a in lab if a < c["type_start"]), i)
                  for i, c in enumerate(cands) if any(a < c["type_start"] for a in lab)]
        if scored:
            cands = [cands[min(scored)[1]]]
    if not cands:
        raise ContextError(f"could not find the statement `{child_type} ... {inst} (...);` in the source; "
                           "a context target needs a plain instance statement (one instance per "
                           "statement)")
    if len(cands) > 1:
        raise ContextError(f"instance {inst!r} of {child_type} appears {len(cands)} times in the source "
                           "(generate branches); name a context module above it")
    return cands[0]


def _conn_style(clean: str, inst: dict[str, int]) -> str:
    body = clean[inst["conn_open"] + 1:inst["conn_close"]].strip()
    if not body:
        return "empty"
    return "named" if body.startswith(".") else "positional"


# -- resolution -------------------------------------------------------------------------------

def _rel(path: str, ancestor: str) -> str:
    return path[len(ancestor) + 1:] if ancestor else path


def _context_netlist(manifest: dict[str, Any], module: str, params: dict[str, Any]) -> dict[str, Any]:
    from fv_tools import frontend_name
    man = dict(manifest)
    man["top"] = module
    man["parameters"] = {k: v for k, v in (params or {}).items() if isinstance(v, int)}
    if frontend_name(manifest) == "q3aformal":
        from fv_q3a_frontend import netlist
        return netlist(man, cross_check=False)
    from fv_domains import yosys_netlist
    return yosys_netlist(man)


def _fanout_ffs(net: Any, bits: list[Any]) -> set[str]:
    from fv_domains import FF_TYPES, MEM_TYPES
    ffs: set[str] = set()
    seen: set[Any] = set()
    queue = deque(b for b in bits if isinstance(b, int))
    while queue:
        b = queue.popleft()
        if b in seen:
            continue
        seen.add(b)
        for cname, pin, _i in net.loads.get(b, []):
            ctype = str(net.cells[cname].get("type"))
            if ctype in FF_TYPES:
                if pin != "CLK":
                    ffs.add(cname)
                continue
            if ctype in MEM_TYPES:
                continue
            dirs = net.cells[cname].get("port_directions") or {}
            for pname, pbits in (net.cells[cname].get("connections") or {}).items():
                if dirs.get(pname, "input") == "output":
                    queue.extend(x for x in pbits if isinstance(x, int))
    return ffs


def register_view(mod: dict[str, Any], rel: str, ports: list[dict[str, Any]]) -> dict[str, Any]:
    """Clocks and resets of a context module, and those of the registers tied to ``rel``.

    ``rel`` is the instance path of the target module inside the context module, ``ports``
    its ports; returns the port clocks of the context module (``clocks``), the clocks of
    the registers feeding the target's inputs, fed by its outputs or inside it
    (``related``), and per clock the reset ports of those registers.
    """
    from fv_domains import FF_TYPES, _ff_info, _Net
    net = _Net(mod)
    bits = {name: [b for b in (n.get("bits") or []) if isinstance(b, int)]
            for name, n in (mod.get("netnames") or {}).items()}
    prefix = rel + "."
    in_bits = [b for p in ports if p.get("direction") == "input" for b in bits.get(prefix + p["name"], [])]
    out_bits = [b for p in ports if p.get("direction") == "output" for b in bits.get(prefix + p["name"], [])]
    ffs = [c for c, cell in net.cells.items() if str(cell.get("type")) in FF_TYPES]
    infos = {c: _ff_info(net, c) for c in ffs}
    fan_in = net.cone(in_bits)[0] if in_bits else set()
    fan_out = _fanout_ffs(net, out_bits)
    inside = {c for c in ffs if str(infos[c].get("name") or "").startswith(prefix)}
    related = (fan_in | fan_out | inside) & set(ffs)

    def key(info: dict[str, Any]) -> tuple[str, str] | None:
        return (info["clock_port"], info.get("edge") or "posedge") if info.get("clock_port") else None

    def resets(cells: set[str] | list[str], clk: tuple[str, str]) -> list[dict[str, str]]:
        out: dict[tuple[str, str, str], int] = {}
        for c in cells:
            if key(infos[c]) != clk:
                continue
            for r in infos[c].get("resets") or []:
                if r.get("port"):
                    k = (r["port"], r["kind"], r["active"])
                    out[k] = out.get(k, 0) + 1
        return [{"signal": s, "kind": k, "active": a, "flops": n}
                for (s, k, a), n in sorted(out.items(), key=lambda x: -x[1])]

    clocks: dict[tuple[str, str], int] = {}
    for c in ffs:
        k = key(infos[c])
        if k:
            clocks[k] = clocks.get(k, 0) + 1
    rel_clocks: dict[tuple[str, str], int] = {}
    for c in related:
        k = key(infos[c])
        if k:
            rel_clocks[k] = rel_clocks.get(k, 0) + 1
    return {
        "flops": len(ffs),
        "related_flops": len(related),
        "clocks": [{"signal": s, "edge": e, "flops": n,
                    "resets": resets(ffs, (s, e))} for (s, e), n in sorted(clocks.items(), key=lambda x: -x[1])],
        "related": [{"signal": s, "edge": e, "flops": n,
                     "resets": resets(related, (s, e))} for (s, e), n in sorted(rel_clocks.items(),
                                                                                key=lambda x: -x[1])],
    }


def _pick_clock(t: dict[str, Any], view: dict[str, Any], pmod: str, inputs: set[str],
                where: str) -> dict[str, Any]:
    want = t.get("clock")
    if isinstance(want, dict) and want.get("signal"):
        sig = str(want["signal"])
        if sig not in inputs:
            raise ContextError(f"clock {sig!r} is not an input port of the context module {pmod}; "
                               f"its inputs: {', '.join(sorted(inputs))}")
        edge = str(want.get("edge") or next((c["edge"] for c in view["clocks"] if c["signal"] == sig),
                                            "posedge"))
        found = next((c for c in view["related"] + view["clocks"] if c["signal"] == sig and c["edge"] == edge),
                     None)
        return {"signal": sig, "edge": edge, "resets": (found or {}).get("resets") or [],
                "why": "named in the target"}
    rel = view["related"]
    if len(rel) == 1:
        c = rel[0]
        n = c["flops"]
        return {**c, "why": f"the clock of the {n} register{'s' if n != 1 else ''} of {pmod} "
                            f"connected to {where}"}
    if len(rel) > 1:
        names = ", ".join(f"{c['signal']} ({c['edge']}, {c['flops']} register"
                          f"{'s' if c['flops'] != 1 else ''})" for c in rel)
        raise ContextError(f"{where} is connected to registers of {len(rel)} clocks of {pmod}: {names}. "
                           "Name the clock its properties sample on in the target's `clock` "
                           f"(an input port of {pmod})")
    if len(view["clocks"]) == 1:
        c = view["clocks"][0]
        return {**c, "why": f"the only clock of {pmod} ({where} reaches no register of {pmod})"}
    names = ", ".join(f"{c['signal']} ({c['edge']})" for c in view["clocks"])
    raise ContextError(f"{where} reaches no register of {pmod}, which has the clocks {names}. "
                       f"Name the clock in the target's `clock` (an input port of {pmod})")


def _pick_reset(t: dict[str, Any], clock: dict[str, Any], view: dict[str, Any], pmod: str,
                inputs: set[str], manifest: dict[str, Any]) -> dict[str, Any]:
    want = t.get("reset")
    cycles = int(((t.get("reset") or {}) if isinstance(t.get("reset"), dict) else {}).get("cycles")
                 or (manifest.get("reset") or {}).get("cycles") or 2)
    every = next((c for c in view["clocks"] if c["signal"] == clock["signal"]
                  and c["edge"] == clock["edge"]), {})
    known = {r["signal"]: r for r in (clock.get("resets") or []) + (every.get("resets") or [])}
    if isinstance(want, dict) and want.get("signal"):
        sig = str(want["signal"])
        if sig not in inputs:
            raise ContextError(f"reset {sig!r} is not an input port of the context module {pmod}")
        base = known.get(sig) or {}
        active = want.get("active") or base.get("active")
        kind = want.get("kind") or base.get("kind")
        if not active or not kind:
            raise ContextError(f"reset {sig!r} of {pmod} drives no register of clock {clock['signal']}; "
                               "give its `active` and `kind` in the target's `reset`")
        return {"signal": sig, "active": active, "kind": kind, "cycles": cycles}
    cands = clock.get("resets") or every.get("resets") or []
    if len(cands) == 1 or (cands and len({(r["signal"], r["kind"], r["active"]) for r in cands}) == 1):
        r = cands[0]
        return {"signal": r["signal"], "active": r["active"], "kind": r["kind"], "cycles": cycles}
    if not cands:
        raise ContextError(f"no reset port of {pmod} resets the registers of clock {clock['signal']}; "
                           f"name it in the target's `reset` (an input port of {pmod})")
    names = ", ".join(f"{r['signal']} ({r['kind']}, active {r['active']})" for r in cands)
    raise ContextError(f"the registers of clock {clock['signal']} in {pmod} use several resets: {names}. "
                       "Name one in the target's `reset`")


def resolve(manifest: dict[str, Any], t: dict[str, Any]) -> dict[str, Any]:
    """Context module, instance, clock, reset and port connections of a context target."""
    from fv_q3a_frontend import Stage, _parent, elaborate
    spec = t.get("context") if isinstance(t.get("context"), dict) else {}
    module = str(t["module"])
    stage = Stage(manifest)
    etop = elaborate(stage, stage.top, manifest.get("parameters") or None)
    top = str(etop.get("top") or stage.top)
    insts = {str(i["path"]): i for i in etop.get("instances") or []}
    inst_paths = set(insts)
    if module == top:
        raise ContextError(f"{module} is the design top: it has no parent to take a clock from. Give "
                           "it `clock` and `reset` (its own ports), or set design.json `top` higher")
    paths = sorted(p for p, i in insts.items() if i.get("module") == module)
    want = str(spec.get("instance") or "")
    if want:
        if want not in paths:
            raise ContextError(f"context.instance {want!r} is not an instance of {module} under {top}"
                               + (f"; its instances: {', '.join(paths)}" if paths else ""))
        path = want
    elif not paths:
        raise ContextError(f"{module} is not instantiated under the design top {top}")
    elif len(paths) > 1:
        raise ContextError(f"{module} has {len(paths)} instances under {top} ({', '.join(paths)}); name "
                           "the one to check in the target's `context.instance`")
    else:
        path = paths[0]
    if "[" in path:
        raise ContextError(f"instance {path} is inside a generate loop or an instance array; a context "
                           "target needs a single, unindexed instance")
    ancestors: list[str] = []
    p = path
    while True:
        p = _parent(p, inst_paths)
        ancestors.append(p)
        if not p:
            break

    def mod_of(ap: str) -> str:
        return top if not ap else str(insts[ap]["module"])

    def params_of(ap: str) -> dict[str, Any]:
        return dict((etop if not ap else insts[ap]).get("parameters") or {})

    def ports_of(ap: str) -> list[dict[str, Any]]:
        return list((etop if not ap else insts[ap]).get("ports") or [])

    forced = str(spec.get("module") or "")
    if forced:
        chosen = [a for a in ancestors if mod_of(a) == forced]
        if not chosen:
            raise ContextError(f"context.module {forced!r} does not contain {module} ({path}); its "
                               f"ancestors are {', '.join(mod_of(a) for a in ancestors)}")
        ancestors = chosen[:1]
    mports = [{"name": str(q["name"]), "direction": str(q["direction"]), "width": int(q["width"])}
              for q in insts[path].get("ports") or []]
    tried: list[str] = []
    pick = None
    for ap in ancestors:
        pmod = mod_of(ap)
        mod = _context_netlist(manifest, pmod, params_of(ap))
        view = register_view(mod, _rel(path, ap), mports)
        if view["clocks"] or forced:
            pick = (ap, pmod, view)
            break
        tried.append(pmod)
    if pick is None:
        raise ContextError(f"no ancestor of {module} ({path}) has a clock (tried "
                           f"{', '.join(tried)}); a context target needs a clocked parent")
    ap, pmod, view = pick
    if not view["clocks"] and not t.get("clock"):
        raise ContextError(f"the context module {pmod} has no register; name its clock in `clock`")
    pports = ports_of(ap)
    inputs = {str(q["name"]) for q in pports if q.get("direction") == "input"}
    where = f"{module} ({path})"
    clock = _pick_clock(t, view, pmod, inputs, where)
    reset = _pick_reset(t, clock, view, pmod, inputs, manifest)

    # Port connections of the target instance (expressions in its parent's scope).
    parent = _parent(path, inst_paths)
    conns = {str(c["port"]): c for c in insts[path].get("connections") or []}
    ports: list[dict[str, Any]] = []
    for q in mports:
        c = conns.get(q["name"]) or {}
        expr = " ".join(str(c.get("expr") or "").split())
        entry = {**q, "expr": expr}
        if q["direction"] not in ("input", "output"):
            entry["observable"] = False
            entry["why"] = f"{q['direction']} ports are not observed"
        elif not expr and q["direction"] == "input":
            entry["observable"] = False
            entry["why"] = "the input is unconnected in the RTL"
        else:
            entry["observable"] = True
        entry["same_net"] = bool(parent == ap and q["direction"] == "input" and expr == q["name"]
                                 and expr in inputs)
        ports.append(entry)
    # Harness inputs: the context module's inputs, renamed when an output of the harness
    # (a target port) has the same name but is another net.
    taken = {q["name"] for q in ports if q["observable"] and not q["same_net"]}
    hin: list[dict[str, Any]] = []
    used: set[str] = set(taken)
    for q in pports:
        if q.get("direction") != "input":
            continue
        name = str(q["name"])
        hname = name
        if name in taken:
            hname = f"ctx_{name}"
            k = 2
            while hname in used:
                hname = f"ctx{k}_{name}"
                k += 1
        used.add(hname)
        hin.append({"name": name, "harness": hname, "width": int(q.get("width") or 1)})
    hmap = {x["name"]: x["harness"] for x in hin}
    for q in pports:
        if q.get("direction") not in ("input", "output"):
            raise ContextError(f"the context module {pmod} has the {q.get('direction')} port "
                               f"{q.get('name')}; only input and output ports are supported")
    chain: list[dict[str, str]] = []
    cur = path
    while cur != ap:
        par = _parent(cur, inst_paths)
        chain.append({"path": cur, "module": str(insts[cur]["module"]), "parent_path": par,
                      "parent_module": mod_of(par), "local": _rel(cur, par)})
        cur = par
    chain.reverse()
    # A parent with several clocks: declare all of them (each with the reset of its
    # registers) so the backends schedule every domain; the properties of the target
    # default to the corresponding clock.
    clocks: list[dict[str, Any]] = []
    resets: list[dict[str, Any]] = []
    if len(view["clocks"]) > 1:
        cyc = reset["cycles"]
        order = [c for c in view["clocks"] if (c["signal"], c["edge"]) == (clock["signal"], clock["edge"])]
        order += [c for c in view["clocks"] if c not in order]
        for c in order:
            sig = hmap.get(c["signal"], c["signal"])
            clocks.append({"name": sig, "signal": sig, "edge": c["edge"]})
            rs = reset if c is order[0] else (c.get("resets") or [None])[0]
            if rs and not any(r["signal"] == hmap.get(rs["signal"], rs["signal"]) for r in resets):
                rsig = hmap.get(rs["signal"], rs["signal"])
                resets.append({"name": rsig, "signal": rsig, "active": rs["active"], "kind": rs["kind"],
                               "cycles": cyc, "clock": sig})
    mparams = {k: v for k, v in (insts[path].get("parameters") or {}).items() if isinstance(v, int)}
    pparams = params_of(ap)
    skipped = sorted(k for k, v in pparams.items() if not isinstance(v, int))
    notes = []
    if skipped:
        notes.append(f"non-integer parameters of {pmod} keep their defaults: {', '.join(skipped)}")
    return {
        "schema": CONTEXT_SCHEMA,
        "target": str(t["id"]),
        "module": module,
        "instance": path,
        "context_module": pmod,
        "context_path": ap,
        "relative_instance": _rel(path, ap),
        "design_top": top,
        "clock": {"signal": hmap.get(clock["signal"], clock["signal"]), "edge": clock["edge"],
                  "port": clock["signal"], "why": clock.get("why", "")},
        "reset": {**reset, "signal": hmap.get(reset["signal"], reset["signal"]), "port": reset["signal"]},
        "clocks": clocks,
        "resets": resets,
        "context_parameters": {k: v for k, v in pparams.items() if isinstance(v, int)},
        "module_parameters": mparams,
        "ports": ports,
        "inputs": hin,
        "outputs": [str(q["name"]) for q in pports if q.get("direction") == "output"],
        "chain": chain,
        "registers": {"context_flops": view["flops"], "related_flops": view["related_flops"],
                      "clocks": [{k: c[k] for k in ("signal", "edge", "flops")} for c in view["clocks"]],
                      "related_clocks": [{k: c[k] for k in ("signal", "edge", "flops")}
                                         for c in view["related"]]},
        "unobservable": [{"port": q["name"], "why": q.get("why", "")} for q in ports if not q["observable"]],
        "notes": notes,
    }


# -- generation -------------------------------------------------------------------------------

def _decl_width(width: int) -> str:
    return f"[{width - 1}:0] " if width > 1 else ""


def _module_sources(manifest: dict[str, Any]) -> list[Path]:
    return list(source_files(manifest)["sources"])


def _locate(sources: list[Path], module: str) -> tuple[Path, str, str, dict[str, int]]:
    for p in sources:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        clean = blank(text)
        if not re.search(r"\bmodule\s+(?:(?:automatic|static)\s+)?" + re.escape(module) + r"\b", clean):
            continue
        pos = find_module(clean, module)
        if pos is None:
            raise ContextError(f"could not parse the header of module {module} in {p}")
        return p, text, clean, pos
    raise ContextError(f"module {module} is not declared in the RTL sources")


_DIRECTIVE = re.compile(r"^\s*(?:import\b[^;]*;|`(?:include|define|timescale|default_nettype|undef)\b.*)$")


def _preamble(text: str, clean: str, upto: int) -> list[str]:
    """Compilation-unit directives (imports, includes, macros) before a module."""
    out: list[str] = []
    lines = text[:upto].splitlines()
    clines = clean[:upto].splitlines()
    depth = 0
    cont = False
    for raw, c in zip(lines, clines):
        if re.match(r"\s*(?:module|macromodule|interface|package|program)\b", c):
            depth += 1
        if re.match(r"\s*(?:endmodule|endinterface|endpackage|endprogram)\b", c):
            depth = max(0, depth - 1)
            continue
        if depth:
            continue
        if cont or _DIRECTIVE.match(c):
            out.append(raw)
            cont = raw.rstrip().endswith("\\")
    return out


def _edit_module(text: str, clean: str, pos: dict[str, int], new_name: str,
                 probes: list[dict[str, Any]], link: dict[str, Any], tid: str,
                 child_is_target: bool) -> str:
    """The module text renamed, with probe ports and the link to the next level down.

    Every insertion stays on an existing line, so line N of the copy is line N of the
    original module: a tool message about the copy maps back to the user's source.
    """
    edits: list[tuple[int, int, str]] = []
    edits.append((pos["name_start"], pos["name_end"], new_name))
    decls = [f"output logic {_decl_width(int(q['width']))}{PROBE}{q['name']}" for q in probes]
    if not decls:
        raise ContextError("no port of the target instance can be observed")
    if _ansi(clean, pos):
        if "ports_open" in pos:
            body = clean[pos["ports_open"] + 1:pos["ports_close"]]
            sep = ", " if body.strip() else ""
            edits.append((pos["ports_close"], pos["ports_close"], sep + ", ".join(decls) + " "))
        else:
            edits.append((pos["semi"], pos["semi"], " (" + ", ".join(decls) + ")"))
    else:
        edits.append((pos["ports_close"], pos["ports_close"],
                      ", " + ", ".join(f"{PROBE}{q['name']}" for q in probes)))
        edits.append((pos["semi"] + 1, pos["semi"] + 1, " " + " ".join(d + ";" for d in decls)))
    inst = find_instance(clean, pos["semi"], pos["end"], link["module"], link["local"])
    style = _conn_style(clean, inst)
    if child_is_target:
        lines: list[str] = []
        fills: list[str] = []
        for q in probes:
            if q.get("expr"):
                lines.append(f"assign {PROBE}{q['name']} = {q['expr']};")
            else:
                fills.append(q["name"])
        if fills:
            body = clean[inst["conn_open"] + 1:inst["conn_close"]]
            if style == "positional":
                raise ContextError(f"output(s) {', '.join(fills)} of {link['local']} are unconnected and "
                                   "the instance uses positional connections; they cannot be observed")
            for name in fills:
                m = re.search(r"\.\s*" + re.escape(name) + r"\s*\(\s*\)", body)
                if m:
                    a = inst["conn_open"] + 1 + m.start()
                    edits.append((a, a + (m.end() - m.start()), f".{name}({PROBE}{name})"))
                else:
                    sep = ", " if body.strip() else ""
                    edits.append((inst["conn_close"], inst["conn_close"], f"{sep}.{name}({PROBE}{name})"))
                    body = body + " x"
        if lines:
            edits.append((inst["stmt_end"] + 1, inst["stmt_end"] + 1, " " + " ".join(lines)))
    else:
        if style == "positional":
            raise ContextError(f"instance {link['local']} uses positional connections; the context "
                               "probes need named connections")
        body = clean[inst["conn_open"] + 1:inst["conn_close"]]
        sep = ", " if body.strip() else ""
        conns = ", ".join(f".{PROBE}{q['name']}({PROBE}{q['name']})" for q in probes)
        edits.append((inst["conn_close"], inst["conn_close"], f"{sep}{conns}"))
        edits.append((inst["type_start"], inst["type_end"], copy_module(link["module"], tid)))
    out = text[pos["start"]:pos["end_after"]]
    base = pos["start"]
    for a, b, rep in sorted(edits, key=lambda e: (e[0], e[1]), reverse=True):
        out = out[:a - base] + rep + out[b - base:]
    return out


def harness_text(manifest: dict[str, Any], ctx: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """The generated file (renamed copies of the context chain and the harness top) and the
    map from its lines back to the original sources."""
    tid = ctx["target"]
    sources = _module_sources(manifest)
    probes = [q for q in ctx["ports"] if q["observable"]]
    chain = ctx["chain"]
    pieces: list[tuple[str, str, int, str]] = []
    pre: list[str] = []
    for k, link in enumerate(chain):
        pmod = link["parent_module"]
        path, text, clean, pos = _locate(sources, pmod)
        for line in _preamble(text, clean, pos["start"]):
            if line not in pre:
                pre.append(line)
        body = _edit_module(text, clean, pos, copy_module(pmod, tid), probes, link, tid,
                            child_is_target=(k == len(chain) - 1))
        header = (f"// Copy of {pmod} ({path}) with the ports of {ctx['relative_instance']} "
                  "exported as fv_probe_* outputs.")
        pieces.append((header, body, text.count("\n", 0, pos["start"]) + 1, str(path)))
    from fv_q3aformal import enum_port_casts
    everything = []
    for p in sources:
        try:
            everything.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    casts = enum_port_casts("\n".join(everything), ctx["context_module"])
    hname = harness_module(tid)
    lines = [f"// Harness of target {tid}: {ctx['module']} ({ctx['instance']}) checked inside "
             f"{ctx['context_module']}, on clock {ctx['clock']['port']} ({ctx['clock']['edge']}).",
             "// Inputs: the context module's inputs. Outputs: the ports of the target instance."]
    mparams = ctx.get("module_parameters") or {}
    if mparams:
        lines.append(f"module {hname} #(")
        lines.append(",\n".join(f"  parameter {k} = {int(v)}" for k, v in mparams.items()))
        lines.append(") (")
    else:
        lines.append(f"module {hname} (")
    decls = [f"  input logic {_decl_width(int(x['width']))}{x['harness']}" for x in ctx["inputs"]]
    decls += [f"  output logic {_decl_width(int(q['width']))}{q['name']}" for q in probes if not q["same_net"]]
    lines.append(",\n".join(decls))
    lines.append(");")
    conns = []
    for x in ctx["inputs"]:
        val = x["harness"]
        if x["name"] in casts:
            val = f"{casts[x['name']]}'({val})"
        conns.append(f".{x['name']}({val})")
    conns += [f".{o}()" for o in ctx.get("outputs") or []]
    for q in probes:
        target = q["name"] if not q["same_net"] else f"{PROBE}{q['name']}_same"
        conns.append(f".{PROBE}{q['name']}({target})")
    for q in probes:
        if q["same_net"]:
            lines.append(f"  logic {_decl_width(int(q['width']))}{PROBE}{q['name']}_same;  // = input {q['name']}")
    pparams = ctx.get("context_parameters") or {}
    override = (" #(" + ", ".join(f".{k}({int(v)})" for k, v in pparams.items()) + ")") if pparams else ""
    top_copy = copy_module(ctx["context_module"], tid)
    lines.append(f"  {top_copy}{override} fv_ctx_inst (")
    lines.append("    " + ",\n    ".join(conns))
    lines.append("  );")
    lines.append("endmodule")
    out: list[str] = ["// Generated by formal-sva/fv_context.py. Do not edit: re-run `fv.py analyze`.",
                      f"// Target {tid}: {ctx['module']} has no clock (or no reset) of its own; it is checked",
                      f"// inside {ctx['context_module']} (instance {ctx['relative_instance'] or ctx['instance']}).",
                      "// The user's RTL is not modified: the modules below are renamed copies whose line N",
                      "// is line N of the original module.", ""]
    out += pre + [""]
    line_map: list[dict[str, Any]] = []
    for header, body, orig_start, path in pieces:
        out.append(header)
        start = len(out) + 1
        out += body.split("\n")
        line_map.append({"start": start, "end": len(out), "file": path, "orig_start": orig_start})
        out.append("")
    out += lines + ["", "`default_nettype wire", ""]
    return "\n".join(out), line_map


def map_lines(text: str, path: str, line_map: list[dict[str, Any]]) -> str:
    """Rewrite ``path:N[:C]`` locations inside a generated context file to the original source."""
    def rep(m: re.Match) -> str:
        n = int(m.group(1))
        for e in line_map:
            if e["start"] <= n <= e["end"]:
                return (f"{e['file']}:{e['orig_start'] + n - e['start']}{m.group(2) or ''} "
                        f"(context copy {path}:{n})")
        return m.group(0)
    return re.sub(re.escape(path) + r":(\d+)((?::\d+)?)", rep, text)


def bind_line(ctx: dict[str, Any], checker_ports: list[str], checker: str = "fv_sva_checker",
              inst: str = "fv_bind") -> str:
    """``bind <context module> checker inst (...)`` with hierarchical references to the target."""
    rel = ctx.get("relative_instance") or ""
    back = {x["harness"]: x["name"] for x in ctx.get("inputs") or []}
    mports = {q["name"] for q in ctx.get("ports") or []}
    conns = []
    for p in checker_ports:
        if p in back:
            conns.append(f".{p}({back[p]})")
        elif p in mports:
            conns.append(f".{p}({rel}.{p})")
        else:
            conns.append(f".{p}({p})")
    return f"bind {ctx['context_module']} {checker} {inst} ({', '.join(conns)});"


# -- driver -----------------------------------------------------------------------------------

def _cache_key(manifest: dict[str, Any], t: dict[str, Any]) -> str:
    from fv_domains import inputs_fingerprint
    try:
        fp = inputs_fingerprint(manifest)
    except Exception:  # noqa: BLE001
        fp = ""
    sel = {k: t.get(k) for k in ("module", "context", "clock", "reset")}
    blob = json.dumps({"fp": fp, "sel": sel, "schema": CONTEXT_SCHEMA,
                       "code": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()},
                      sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def prepare(manifest: dict[str, Any], t: dict[str, Any], out_dir: Path) -> dict[str, Any]:
    """Resolve (or reuse) the context of target ``t`` and write its harness under ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cpath = out_dir / "context.json"
    hpath = out_dir / f"{harness_module(str(t['id']))}.sv"
    key = _cache_key(manifest, t)
    if cpath.is_file() and hpath.is_file():
        try:
            old = read_json(cpath)
            if old.get("cache_key") == key:
                return old
        except Exception:  # noqa: BLE001
            pass
    ctx = resolve(manifest, t)
    text, ctx["line_map"] = harness_text(manifest, ctx)
    write_text(hpath, text)
    ctx["harness_file"] = str(hpath)
    ctx["harness_module"] = harness_module(str(t["id"]))
    ctx["cache_key"] = key
    write_json(cpath, ctx)
    return ctx


def summary(ctx: dict[str, Any]) -> dict[str, Any]:
    """The short form reports carry."""
    return {"module": ctx.get("context_module"), "instance": ctx.get("instance"),
            "clock": ctx.get("clock", {}).get("port"), "edge": ctx.get("clock", {}).get("edge"),
            "reset": ctx.get("reset", {}).get("port"), "why": ctx.get("clock", {}).get("why"),
            "unobservable": [u["port"] for u in ctx.get("unobservable") or []]}

