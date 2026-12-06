"""Structural clock/reset-domain analysis and clock-domain-crossing (CDC) report.

From the elaborated, flattened register graph this module derives, without any
LLM input.  The graph comes from the RTL frontend: Q3AFORMAL by default
(``fv_q3a_frontend.netlist``: elaboration + structural dataflow, cross-checked
with Q3AFORMAL's event schedule) or Yosys (``proc; flatten``) when
``formal.frontend`` is ``yosys``.  Both produce the same Yosys-JSON shape:

* every clock: a top-level input that drives a flip-flop clock pin (through
  buffers/inverters), with its edge(s) and flop count; clocks produced by logic
  or by a flop are reported as derived/gated;
* every reset: top-level inputs that drive asynchronous reset pins (async) or
  are merged into synchronous resets (``$sdff``), with polarity and the clock
  domain(s) that use them;
* the domain of every top-level port (which clock domain produces an output,
  which domains consume an input) -> ``signal_domains`` for the contract
  validator;
* every clock-domain crossing: a flop in domain B whose data/enable cone reaches
  a flop of domain A, classified as a two-flop synchronizer, a multi-bit
  synchronizer, logic before the synchronizer, or unsynchronized; and async
  reset crossings.

The analysis is structural.  It does not prove metastability safety or data
coherency; it tells the engineer (and the handoff report) where to look.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    project_root,
    read_json,
    rel_to,
    run_cmd,
    source_files,
    which_yosys,
    write_json,
    write_text,
)

DOMAINS_SCHEMA_VERSION = "1.0"

# Flip-flop cell types and their pins.
FF_TYPES = {
    "$dff", "$dffe", "$adff", "$adffe", "$sdff", "$sdffe", "$sdffce",
    "$aldff", "$aldffe", "$dffsr", "$dffsre",
}
BUF_TYPES = {"$buf", "$pos", "$_BUF_"}
INV_TYPES = {"$not", "$_NOT_", "$logic_not"}
MEM_TYPES = {"$mem", "$mem_v2"}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _qpath(p: Path | str) -> str:
    s = str(p)
    return f'"{s}"' if any(c.isspace() for c in s) else s


def _param_int(value: Any, default: int = 1) -> int:
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    if not text:
        return default
    try:
        return int(text, 2) if set(text) <= {"0", "1"} else int(text)
    except ValueError:
        return default


def inputs_fingerprint(manifest: dict[str, Any]) -> str:
    """What the domain analysis depends on: the RTL, defines, top, parameters, declared
    clocks and resets, CDC settings and the RTL frontend's build. A different value means a
    saved cdc.json is stale, for example after a q3aformal upgrade changed what its frontend
    accepts or how it schedules clocks."""
    from fv_tools import backend_version, frontend_config, frontend_name
    h = hashlib.sha256()
    src = source_files(manifest)
    for p in src["sources"]:
        h.update(str(p).encode())
        try:
            h.update(Path(p).read_bytes())
        except OSError:
            pass
    try:
        fe = frontend_name(manifest)
    except FvError:
        fe = ""
    try:
        cfg = frontend_config(manifest) if fe == "q3aformal" else {"kind": "yosys", "executable": "yosys"}
        version = backend_version(cfg)
    except Exception:  # noqa: BLE001 - a missing tool must not fail the fingerprint
        version = ""
    meta = {
        "defines": list(src["defines"]), "include_dirs": [str(i) for i in src["include_dirs"]],
        "top": manifest.get("top"), "parameters": manifest.get("parameters"),
        "clock": manifest.get("clock"), "reset": manifest.get("reset"),
        "clocks": manifest.get("clocks"), "resets": manifest.get("resets"),
        "cdc": ((manifest.get("formal") or {}).get("cdc")), "frontend": fe, "frontend_version": version,
    }
    h.update(json.dumps(meta, sort_keys=True, default=str).encode())
    return h.hexdigest()


def cdc_is_stale(manifest: dict[str, Any], path: Path) -> bool:
    """True when the saved cdc.json is missing, unreadable or built from other inputs."""
    if not path.is_file():
        return True
    try:
        saved = read_json(path).get("inputs_sha256")
    except FvError:
        return True
    try:
        return saved != inputs_fingerprint(manifest)
    except Exception:  # noqa: BLE001 - when in doubt keep the file (best effort report)
        return False


def netlist(manifest: dict[str, Any], out_json: Path | None = None,
            timeout_s: int = 300) -> dict[str, Any]:
    """Flattened register graph of the top, from the configured RTL frontend."""
    from fv_tools import frontend_name
    if frontend_name(manifest) == "q3aformal":
        from fv_q3a_frontend import netlist as q3a_netlist
        return q3a_netlist(manifest)
    return yosys_netlist(manifest, out_json, timeout_s)


def yosys_netlist(manifest: dict[str, Any], out_json: Path | None = None,
                  timeout_s: int = 300) -> dict[str, Any]:
    """Elaborate and flatten the RTL with Yosys; return the top module's Yosys JSON."""
    top = manifest.get("top")
    if not top:
        raise FvError("design manifest has no `top` module")
    src = source_files(manifest)
    if src["missing"]:
        raise FvError("missing RTL source(s): " + ", ".join(src["missing"]))
    if not src["sources"]:
        raise FvError("design manifest has no RTL sources")
    root = project_root(manifest)
    out_json = out_json or (Path(manifest["_paths"]["build"]) / "domains" / "netlist.json" if manifest.get("_paths") else root / "formal" / "build" / "domains" / "netlist.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    parts = ["read_verilog -formal -sv -DSYNTHESIS -DVLSIT_SYNTHESIS"]
    parts += [f"-I{_qpath(i)}" for i in src["include_dirs"]]
    parts += [f"-D{d}" for d in src["defines"]]
    parts += [_qpath(s) for s in src["sources"]]
    chparams = "".join(f" -chparam {k} {v}" for k, v in (manifest.get("parameters") or {}).items())
    script = (" ".join(parts) + f"; hierarchy -top {top}{chparams}; proc; flatten; "
              "opt_expr; opt_clean; opt_dff; opt_clean; "
              f"write_json {_qpath(out_json)}")
    res = run_cmd([which_yosys(), "-p", script], cwd=out_json.parent, timeout_s=timeout_s)
    if res["timed_out"] or not out_json.is_file():
        errors = "\n".join(l for l in res["output"].splitlines() if "ERROR" in l)
        raise FvError("Yosys could not elaborate the RTL for domain analysis.\n"
                      + (errors or res["output"][-2000:]))
    data = read_json(out_json)
    mod = (data.get("modules") or {}).get(top)
    if not mod:
        raise FvError(f"Yosys netlist has no module {top!r}")
    mod.setdefault("attributes", {})["frontend"] = "yosys"
    return mod


class _Net:
    """Bit-level connectivity of one flattened module."""

    def __init__(self, mod: dict[str, Any]):
        self.mod = mod
        self.cells: dict[str, dict[str, Any]] = mod.get("cells") or {}
        self.driver: dict[Any, tuple[str, str, int]] = {}
        self.loads: dict[Any, list[tuple[str, str, int]]] = defaultdict(list)
        self.input_bit: dict[Any, tuple[str, int]] = {}
        self.output_ports: dict[str, list[Any]] = {}
        self.input_ports: dict[str, list[Any]] = {}
        for name, port in (mod.get("ports") or {}).items():
            bits = list(port.get("bits") or [])
            if port.get("direction") == "input":
                self.input_ports[name] = bits
                for i, b in enumerate(bits):
                    if isinstance(b, int):
                        self.input_bit[b] = (name, i)
            elif port.get("direction") in ("output", "inout"):
                self.output_ports[name] = bits
        for cname, cell in self.cells.items():
            dirs = cell.get("port_directions") or {}
            for pname, bits in (cell.get("connections") or {}).items():
                d = dirs.get(pname, "input")
                for i, b in enumerate(bits):
                    if not isinstance(b, int):
                        continue
                    if d == "output":
                        self.driver[b] = (cname, pname, i)
                    else:
                        self.loads[b].append((cname, pname, i))
        self.bit_name: dict[Any, str] = {}
        for nname, net in (mod.get("netnames") or {}).items():
            if net.get("hide_name"):
                continue
            for i, b in enumerate(net.get("bits") or []):
                if isinstance(b, int) and b not in self.bit_name:
                    width = len(net.get("bits") or [])
                    self.bit_name[b] = nname if width == 1 else f"{nname}[{i}]"

    def conn(self, cell: str, pin: str) -> list[Any]:
        return list((self.cells[cell].get("connections") or {}).get(pin) or [])

    def trace_buffers(self, bit: Any) -> tuple[Any, bool, list[str]]:
        """Follow buffers/inverters backwards. Returns (bit, inverted, logic_cells)."""
        inverted = False
        seen = set()
        while isinstance(bit, int) and bit in self.driver and bit not in seen:
            seen.add(bit)
            cname, _pin, idx = self.driver[bit]
            ctype = self.cells[cname].get("type")
            if ctype in BUF_TYPES or ctype in INV_TYPES:
                ins = self.conn(cname, "A")
                if len(ins) != len(self.conn(cname, "Y")) and len(ins) != 1:
                    break
                bit = ins[idx] if idx < len(ins) else ins[0]
                if ctype in INV_TYPES:
                    inverted = not inverted
                continue
            return bit, inverted, [cname]
        return bit, inverted, []

    def cone(self, bits: list[Any]) -> tuple[set[str], set[str], bool, set[str]]:
        """Combinational fan-in of `bits`.

        Returns (state cells reached, input ports reached, any logic crossed,
        memory cells reached).
        """
        ffs: set[str] = set()
        ports: set[str] = set()
        mems: set[str] = set()
        logic = False
        queue = deque(b for b in bits if isinstance(b, int))
        seen: set[Any] = set()
        while queue:
            b = queue.popleft()
            if b in seen:
                continue
            seen.add(b)
            if b in self.input_bit:
                ports.add(self.input_bit[b][0])
                continue
            drv = self.driver.get(b)
            if not drv:
                continue
            cname, _pin, _idx = drv
            ctype = str(self.cells[cname].get("type"))
            if ctype in FF_TYPES:
                ffs.add(cname)
                continue
            if ctype in MEM_TYPES:
                mems.add(cname)
                continue
            if ctype not in BUF_TYPES:
                logic = True
            dirs = self.cells[cname].get("port_directions") or {}
            for pname, pbits in (self.cells[cname].get("connections") or {}).items():
                if dirs.get(pname, "input") != "output":
                    queue.extend(x for x in pbits if isinstance(x, int))
        return ffs, ports, logic, mems


def _ff_info(net: _Net, cname: str) -> dict[str, Any]:
    cell = net.cells[cname]
    ctype = str(cell.get("type"))
    params = cell.get("parameters") or {}
    info: dict[str, Any] = {"cell": cname, "type": ctype,
                            "src": (cell.get("attributes") or {}).get("src", "")}
    clk_bits = net.conn(cname, "CLK")
    info["width"] = int((cell.get("attributes") or {}).get("q3a_width") or len(net.conn(cname, "Q")))
    q = net.conn(cname, "Q")
    # Strip only a trailing bit index: generate scopes (`gen[0].u.r`) keep theirs.
    names = sorted({re.sub(r"\[\d+\]$", "", net.bit_name[b]) for b in q if b in net.bit_name})
    info["name"] = names[0] if names else cname
    if clk_bits:
        bit, inv, logic = net.trace_buffers(clk_bits[0])
        pol = _param_int(params.get("CLK_POLARITY"), 1)
        edge_pos = (pol == 1) != inv
        info["edge"] = "posedge" if edge_pos else "negedge"
        if bit in net.input_bit:
            info["clock_port"] = net.input_bit[bit][0]
        else:
            drv = net.driver.get(bit)
            info["clock_port"] = None
            if drv and str(net.cells[drv[0]].get("type")) in FF_TYPES:
                info["clock_derived_from_ff"] = drv[0]
            else:
                _f, ports, _l, _m = net.cone([bit])
                info["clock_gated_from"] = sorted(ports)
    for pin, kind, pol_key in (("ARST", "async", "ARST_POLARITY"),
                               ("SRST", "sync", "SRST_POLARITY"),
                               ("CLR", "async", "CLR_POLARITY"),
                               ("ALOAD", "async", "ALOAD_POLARITY")):
        bits = net.conn(cname, pin)
        if not bits:
            continue
        bit, inv, logic = net.trace_buffers(bits[0])
        pol = _param_int(params.get(pol_key), 1)
        active_high = (pol == 1) != inv
        entry = {"pin": pin, "kind": kind, "active": "high" if active_high else "low"}
        if bit in net.input_bit:
            entry["port"] = net.input_bit[bit][0]
        else:
            ffs, ports, _l, _m = net.cone([bit])
            entry["from_ffs"] = sorted(ffs)
            entry["from_ports"] = sorted(ports)
        info.setdefault("resets", []).append(entry)
    return info


def _domain_key(info: dict[str, Any]) -> str:
    port = info.get("clock_port")
    if port:
        return port if info.get("edge") == "posedge" else f"{port}@negedge"
    if info.get("clock_derived_from_ff"):
        return f"derived:{info['clock_derived_from_ff']}"
    if info.get("clock_gated_from"):
        return "gated:" + "+".join(info["clock_gated_from"])
    return "global"


def blackboxes(mod: dict[str, Any]) -> list[str]:
    """Modules left undefined after elaboration (their outputs are unconstrained)."""
    found = {str(c.get("type")) for c in (mod.get("cells") or {}).values()
             if not str(c.get("type") or "").startswith("$")}
    found |= set((mod.get("attributes") or {}).get("q3a_blackboxes") or [])
    return sorted(found)


# Optional (design.json formal.cdc.sync_cells): a regex on register names that marks a
# library synchronizer cell whose internals the structural check cannot see. Off by
# default: a register merely *named* "sync" must never hide an unsafe crossing.
DEFAULT_SYNC_CELL_RE = None


def _self_chain(net: "_Net", cname: str, d_bits: list[Any]) -> tuple[int, int] | None:
    """A multi-bit flop whose D bits come either straight from another flop's Q or
    from its own Q (a shift register kept as one vector, e.g. a library 2-FF
    synchronizer cell's `reg_chain[1:0]`). Returns (#external input bits, #chained bits)."""
    ext = chained = 0
    for b in d_bits:
        if not isinstance(b, int):
            return None
        drv = net.driver.get(b)
        if not drv:
            return None
        if drv[0] == cname and drv[1] == "Q":
            chained += 1
        elif str(net.cells[drv[0]].get("type")) in FF_TYPES and drv[1] == "Q":
            ext += 1
        else:
            return None
    return (ext, chained) if ext and chained else None


def analyze_module(mod: dict[str, Any], sync_cell_re: str | None = None) -> dict[str, Any]:
    net = _Net(mod)
    pattern = sync_cell_re or DEFAULT_SYNC_CELL_RE
    sync_name = re.compile(pattern) if pattern else re.compile(r"(?!x)x")   # never matches
    ffs = {c: _ff_info(net, c) for c, cell in net.cells.items()
           if str(cell.get("type")) in FF_TYPES}
    for info in ffs.values():
        info["domain"] = _domain_key(info)

    # -- clocks ------------------------------------------------------------------------------
    clocks: dict[str, dict[str, Any]] = {}
    for info in ffs.values():
        key = info["domain"]
        c = clocks.setdefault(key, {"name": key, "signal": info.get("clock_port"),
                                    "edge": info.get("edge"), "flops": 0, "bits": 0,
                                    "kind": "port" if info.get("clock_port") else key.split(":")[0]})
        c["flops"] += 1
        c["bits"] += info["width"]
        if info.get("clock_derived_from_ff"):
            c["derived_from_ff"] = info["clock_derived_from_ff"]
            c["source_domain"] = ffs.get(info["clock_derived_from_ff"], {}).get("domain")
        if info.get("clock_gated_from"):
            c["gated_from"] = info["clock_gated_from"]

    # -- resets ------------------------------------------------------------------------------
    resets: dict[str, dict[str, Any]] = {}
    # A reset synchronizer (async assert, sync release) drives the reset pins of
    # the logic from a flop whose own async reset is the port: attribute the
    # reset to that port.
    def _through_sync(r: dict[str, Any]) -> dict[str, Any]:
        if r.get("port") or not r.get("from_ffs") or r.get("from_ports"):
            return r
        ports = set()
        for c in r["from_ffs"]:
            src = ffs.get(c) or {}
            # A reset synchronizer stage samples a constant or another stage of the
            # same chain: its data cone reaches no port and no other-domain flop.
            _f, d_ports, _l, _m = net.cone(net.conn(c, "D"))
            if d_ports or any((ffs.get(x) or {}).get("domain") != src.get("domain") for x in _f):
                return r
            for rr in src.get("resets") or []:
                if rr.get("port") and rr.get("kind") == "async":
                    ports.add((rr["port"], rr["active"]))
        if len(ports) == 1:
            port, active = next(iter(ports))
            return {**r, "port": port, "active": active, "synchronized": True}
        return r

    for info in ffs.values():
        info["resets"] = [_through_sync(r) for r in info.get("resets") or []]
    for info in ffs.values():
        for r in info.get("resets") or []:
            port = r.get("port")
            key = port or ("logic:" + "+".join(r.get("from_ports") or r.get("from_ffs") or ["?"]))
            e = resets.setdefault(key, {"name": key, "signal": port, "kind": r["kind"],
                                        "active": r["active"], "domains": defaultdict(int),
                                        "flops": 0})
            if r.get("synchronized"):
                e["synchronized"] = True
            if e["kind"] != r["kind"]:
                e["kind"] = "mixed"
            if e["active"] != r["active"]:
                e["active"] = "mixed"
            e["domains"][info["domain"]] += 1
            e["flops"] += 1
            if not port:
                e["from_ffs"] = r.get("from_ffs")
                e["from_ports"] = r.get("from_ports")
    for e in resets.values():
        doms = dict(e["domains"])
        e["domains"] = doms
        e["clock"] = max(doms, key=doms.get) if doms else None

    # -- port domains -------------------------------------------------------------------------
    clock_ports = {c["signal"] for c in clocks.values() if c.get("signal")}
    reset_ports = {r["signal"] for r in resets.values() if r.get("signal")}
    signal_domains: dict[str, list[str]] = {}
    for name, bits in net.output_ports.items():
        reached, _ports, _logic, mems = net.cone(bits)
        doms = sorted({ffs[c]["domain"] for c in reached})
        signal_domains[name] = doms
    consumers: dict[str, set[str]] = defaultdict(set)
    for info in ffs.values():
        data_bits = net.conn(info["cell"], "D") + net.conn(info["cell"], "EN") + net.conn(info["cell"], "SRST")
        _r, ports, _l, _m = net.cone(data_bits)
        for p in ports:
            consumers[p].add(info["domain"])
    for name in net.input_ports:
        if name in clock_ports:
            signal_domains[name] = []
            continue
        signal_domains[name] = sorted(consumers.get(name, set()))

    reset_bits = {b for name in reset_ports for b in net.input_ports.get(name, [])}
    # -- crossings ----------------------------------------------------------------------------
    # First pass: two-flop synchronizer stages, so data qualified by a
    # synchronized control can be recognised as a handshake crossing.
    sync_stages: set[str] = set()
    for info in ffs.values():
        cname = info["cell"]
        d_bits = net.conn(cname, "D")
        reached, _p, logic, _m = net.cone(d_bits)
        src = [c for c in reached if ffs[c]["domain"] != info["domain"]]
        if not src:
            continue
        if (logic and info["width"] >= 2 and not net.conn(cname, "EN") and len(src) == 1
                and set(reached) == {cname, *src}):
            sync_stages.add(cname)     # frontend-abstracted chain (reported possible_sync_chain)
            continue
        if logic:
            continue
        if _self_chain(net, cname, d_bits) or sync_name.search(str(info.get("name") or "")):
            sync_stages.add(cname)     # one-vector shift-register / named synchronizer cell
            continue
        loads = [ld for b in net.conn(cname, "Q") if isinstance(b, int) for ld in net.loads.get(b, [])]
        if loads and all(ld[0] in ffs and ld[1] == "D" and ffs[ld[0]]["domain"] == info["domain"]
                         for ld in loads):
            sync_stages.add(cname)
            sync_stages.update(ld[0] for ld in loads)
            # Later same-domain stages (edge detectors) are part of the synchronizer too.
            frontier = [ld[0] for ld in loads]
            for _ in range(3):
                nxt = []
                for c in frontier:
                    for b in net.conn(c, "Q"):
                        for ld in net.loads.get(b, []) if isinstance(b, int) else []:
                            if ld[0] in ffs and ld[1] == "D" and ffs[ld[0]]["domain"] == info["domain"] \
                                    and ld[0] not in sync_stages:
                                sync_stages.add(ld[0])
                                nxt.append(ld[0])
                frontier = nxt

    crossings: list[dict[str, Any]] = []
    for info in ffs.values():
        cname = info["cell"]
        d_bits = net.conn(cname, "D")
        srst = net.conn(cname, "SRST")
        srst_is_reset = bool(srst) and net.trace_buffers(srst[0])[0] in reset_bits
        ctrl_bits = net.conn(cname, "EN") + ([] if srst_is_reset else srst)
        reached, rports, logic, mems = net.cone(d_bits + ctrl_bits)
        src_ffs = sorted(c for c in reached if ffs[c]["domain"] != info["domain"])
        if not src_ffs:
            continue
        direct = (not logic and all(
            b in net.driver and net.driver[b][0] in src_ffs and net.driver[b][1] == "Q"
            for b in d_bits if isinstance(b, int)) and not ctrl_bits)
        # A synchronous-reset mux in front of the first stage is not a CDC hazard:
        # the only extra input is the destination domain's own reset port.
        if not direct and not ctrl_bits and set(reached) <= set(src_ffs) \
                and rports and rports <= reset_ports and len(src_ffs) == 1:
            direct = True
        # Second stage: every load of Q is a same-domain flop D pin, directly.
        q_bits = net.conn(cname, "Q")
        loads = [ld for b in q_bits if isinstance(b, int) for ld in net.loads.get(b, [])]
        second = [ld for ld in loads if ld[0] in ffs and ld[1] == "D"
                  and ffs[ld[0]]["domain"] == info["domain"]]
        only_sync_loads = bool(loads) and len(second) == len(loads)
        d_reached, _dp, d_logic, _dm = net.cone(d_bits)
        d_src_only = bool(d_reached) and all(ffs[c]["domain"] != info["domain"] for c in d_reached)
        ctrl_reached, ctrl_ports, _cl, _cm = net.cone(ctrl_bits) if ctrl_bits else (set(), set(), False, set())
        ctrl_synced = bool(ctrl_reached) and all(
            ffs[c]["domain"] == info["domain"] for c in ctrl_reached) and bool(ctrl_reached & sync_stages)
        # A hold-mux (D = EN ? src : Q) is how proc/opt express an enable without $dffe.
        mux_hold = d_logic and bool((d_reached - {info["cell"]}) & sync_stages) and info["cell"] in d_reached
        chain = _self_chain(net, cname, d_bits) if not ctrl_bits else None
        # Bundled data: captured when a synchronized strobe (in the enable cone) fires,
        # possibly through decode logic, from registers of the other domain only.
        bundled = (bool(ctrl_reached & sync_stages) and d_reached
                   and all(ffs[c]["domain"] != info["domain"] or c == info["cell"] or c in sync_stages
                           for c in d_reached)
                   and not (net.cone(d_bits)[1] - reset_ports))
        # q3aformal abstracts a multi-bit register as one node: D = f(other-domain Q, own Q)
        # with width >= 2 looks like a synchronizer chain but could also be a feedback register.
        abstract_chain = (not chain and not ctrl_bits and info["width"] >= 2
                          and set(d_reached) == {info["cell"], *src_ffs} and len(src_ffs) == 1
                          and not (net.cone(d_bits)[1] - reset_ports))
        named_sync = (not ctrl_bits and not d_logic and d_src_only
                      and bool(sync_name.search(str(info.get("name") or ""))))
        if chain and chain[1] >= chain[0]:
            # Shift register in one flop vector: every external bit passes >= 2 stages.
            cls = "multi_bit_sync" if chain[0] > 1 else "two_flop_sync"
        elif named_sync:
            cls = "multi_bit_sync" if info["width"] > 1 else "two_flop_sync"
        elif direct and only_sync_loads:
            cls = "multi_bit_sync" if info["width"] > 1 else "two_flop_sync"
        elif (ctrl_synced and d_src_only and not d_logic) or (
                mux_hold and all(ffs[c]["domain"] != info["domain"] or c in sync_stages
                                 or c == info["cell"] for c in d_reached)) or bundled:
            cls = "handshake_data"
        elif abstract_chain:
            cls = "possible_sync_chain"
        elif only_sync_loads:
            cls = "logic_before_sync"
        else:
            cls = "unsynchronized"
        severity = {"two_flop_sync": "info", "multi_bit_sync": "warning",
                    "handshake_data": "info", "possible_sync_chain": "warning",
                    "logic_before_sync": "error", "unsynchronized": "error"}[cls]
        crossings.append({
            "id": f"CDC-{len(crossings) + 1:03d}",
            "class": cls,
            "severity": severity,
            "from_domains": sorted({ffs[c]["domain"] for c in src_ffs}),
            "to_domain": info["domain"],
            "source": sorted({ffs[c]["name"] for c in src_ffs}),
            "destination": info["name"],
            "width": info["width"],
            "second_stage": sorted({ffs[ld[0]]["name"] for ld in second}),
            "src": info.get("src"),
        })
    mem_seen: set[tuple[str, str]] = set()
    for info in ffs.values():
        _r, _p, _l, mems = net.cone(net.conn(info["cell"], "D"))
        for mem in sorted(mems):
            wclk = net.conn(mem, "WR_CLK")
            if not wclk:
                continue
            bit, _inv, _lg = net.trace_buffers(wclk[0])
            wdom = net.input_bit[bit][0] if bit in net.input_bit else None
            if not wdom or wdom == info["domain"] or (mem, info["domain"]) in mem_seen:
                continue
            mem_seen.add((mem, info["domain"]))
            crossings.append({
                "id": f"CDC-{len(crossings) + 1:03d}",
                "class": "memory_crossing",
                "severity": "info",
                "from_domains": [wdom],
                "to_domain": info["domain"],
                "source": [str((net.cells[mem].get("parameters") or {}).get("MEMID") or mem).lstrip("\\")],
                "destination": info["name"],
                "width": info["width"],
                "second_stage": [],
                "src": info.get("src"),
                "note": "RAM written in one domain, read in another: safe only if the pointer "
                        "protocol never reads a word that is being written; check it with properties",
            })
    for info in ffs.values():
        for r in info.get("resets") or []:
            if r["kind"] != "async" or r.get("port"):
                continue
            src_doms = sorted({ffs[c]["domain"] for c in r.get("from_ffs") or [] if c in ffs}
                              - {info["domain"]})
            if src_doms:
                crossings.append({
                    "id": f"CDC-{len(crossings) + 1:03d}",
                    "class": "async_reset_crossing",
                    "severity": "warning",
                    "from_domains": src_doms,
                    "to_domain": info["domain"],
                    "source": sorted({ffs[c]["name"] for c in r.get("from_ffs") or [] if c in ffs}),
                    "destination": info["name"],
                    "width": info["width"],
                    "second_stage": [],
                    "src": info.get("src"),
                })

    port_clocks = [c for c in clocks.values() if c.get("kind") == "port"]
    counts = defaultdict(int)
    for c in crossings:
        counts[c["class"]] += 1
    attrs = mod.get("attributes") or {}
    frontend = {"name": attrs.get("frontend") or "yosys"}
    for key, out in (("q3a_cross_check", "cross_check"), ("q3a_notes", "notes"),
                     ("q3a_pruned_sources", "pruned_sources")):
        if attrs.get(key):
            frontend[out] = attrs[key]
    return {
        "schema_version": DOMAINS_SCHEMA_VERSION,
        "frontend": frontend,
        "blackboxes": blackboxes(mod),
        "clocks": sorted(clocks.values(), key=lambda c: (-c["flops"], c["name"])),
        "resets": sorted(resets.values(), key=lambda r: (-r["flops"], r["name"])),
        "signal_domains": signal_domains,
        "crossings": crossings,
        "summary": {
            "flops": len(ffs),
            "clock_domains": len(clocks),
            "port_clocks": len(port_clocks),
            "multi_domain": len(clocks) > 1,
            "resets": len(resets),
            "crossings": len(crossings),
            "by_class": dict(counts),
            "unsafe": counts.get("unsynchronized", 0) + counts.get("logic_before_sync", 0),
        },
    }


def suggested_design(doc: dict[str, Any]) -> dict[str, Any]:
    """design.json `clock`/`reset`/`clocks`/`resets` suggested from the analysis."""
    port_clocks = [c for c in doc.get("clocks") or [] if c.get("signal")]
    clocks = []
    for c in port_clocks:
        entry = {"name": c["name"], "signal": c["signal"], "edge": c.get("edge") or "posedge",
                 "domain": c["name"], "inferred": True}
        clocks.append(entry)
    for c in doc.get("clocks") or []:
        if c.get("kind") == "derived" and c.get("source_domain"):
            clocks.append({"name": c["name"], "signal": None, "domain": c["name"],
                           "source": c.get("source_domain"), "inferred": True,
                           "note": "clock generated by a flop inside the design; declare "
                                   "`source`/`divide_by` if it is a divided clock"})
    resets = []
    for r in doc.get("resets") or []:
        if not r.get("signal"):
            continue
        kind = r["kind"] if r["kind"] in ("async", "sync") else "unknown"
        active = r["active"] if r["active"] in ("low", "high") else "low"
        resets.append({"name": r["signal"], "signal": r["signal"], "active": active,
                       "kind": kind, "cycles": 2, "clock": r.get("clock"),
                       "domain": r.get("clock"), "inferred": True})
    out: dict[str, Any] = {}
    if port_clocks:
        out["clock"] = {"signal": port_clocks[0]["signal"],
                        "edge": port_clocks[0].get("edge") or "posedge", "inferred": True}
    primary_reset = next((r for r in resets if r.get("clock") == (clocks[0]["name"] if clocks else None)),
                         resets[0] if resets else None)
    if primary_reset:
        out["reset"] = {k: primary_reset[k] for k in ("signal", "active", "kind", "cycles")}
        out["reset"]["inferred"] = True
    if len(clocks) > 1 or len(resets) > 1:
        out["clocks"] = clocks
        out["resets"] = resets
    return out


def apply_related_clocks(doc: dict[str, Any], manifest: dict[str, Any]) -> None:
    """Clocks declared related (same source, fixed phase: `clocks[].related_to`) do not
    cross asynchronously: their crossings are reported as `related_clocks` (info)."""
    groups: dict[str, str] = {}
    clocks = manifest.get("clocks") or []
    by_name = {str(c.get("name")): c for c in clocks}
    def sig(c: dict[str, Any]) -> str:
        return str(c.get("signal") or c.get("name") or "")
    for c in clocks:
        rel = c.get("related_to")
        if rel:
            root = by_name.get(str(rel)) or next((x for x in clocks if sig(x) == str(rel)), None)
            groups[sig(c)] = sig(root) if root else str(rel)
    if not groups:
        return
    def group(dom: str) -> str:
        base = dom.split("@")[0]
        return groups.get(base, base)
    for x in doc.get("crossings") or []:
        if x["class"] in ("async_reset_crossing",):
            continue
        if all(group(f) == group(x["to_domain"]) for f in x.get("from_domains") or []):
            x["class"], x["severity"] = "related_clocks", "info"
            x["note"] = "source and destination clocks are declared related (clocks[].related_to)"
    counts: dict[str, int] = defaultdict(int)
    for x in doc.get("crossings") or []:
        counts[x["class"]] += 1
    doc["summary"]["by_class"] = dict(counts)
    doc["summary"]["unsafe"] = counts.get("unsynchronized", 0) + counts.get("logic_before_sync", 0)


def analyze(manifest: dict[str, Any], write: bool = True) -> dict[str, Any]:
    root = project_root(manifest)
    mod = netlist(manifest)
    cdc_cfg = ((manifest.get("formal") or {}).get("cdc") or {})
    doc = analyze_module(mod, cdc_cfg.get("sync_cells"))
    apply_related_clocks(doc, manifest)
    doc["generated_at"] = _now()
    try:
        doc["inputs_sha256"] = inputs_fingerprint(manifest)
    except Exception:  # noqa: BLE001
        doc["inputs_sha256"] = ""
    doc["design"] = {"name": manifest.get("name"), "top": manifest.get("top")}
    doc["declared"] = {
        "clocks": manifest.get("clocks") or ([manifest["clock"]] if manifest.get("clock") else []),
        "resets": manifest.get("resets") or ([manifest["reset"]] if manifest.get("reset") else []),
    }
    doc["mismatches"] = declared_mismatches(doc, manifest)
    if write:
        reports = Path(manifest["_paths"]["reports"])
        schemas = Path(manifest["_paths"].get("interface", root / "formal/schemas/x")).parent
        paths = {"domains_json": schemas / "domains.json",
                 "cdc_json": reports / "cdc.json", "cdc_md": reports / "cdc.md"}
        doc["artifacts"] = {k: rel_to(root, v) for k, v in paths.items()}
        write_json(paths["domains_json"], doc)
        from fv_common import is_engine_target
        if is_engine_target(manifest):
            doc["artifacts"] = {"domains_json": rel_to(root, paths["domains_json"])}
        else:
            write_json(paths["cdc_json"], doc)
            write_text(paths["cdc_md"], markdown(doc))
    return doc


def declared_mismatches(doc: dict[str, Any], manifest: dict[str, Any]) -> list[str]:
    """Clocks/resets found in the RTL but not declared in design.json (and vice versa)."""
    out: list[str] = []
    declared_clk = {str(c.get("signal")) for c in (manifest.get("clocks") or [])
                    if c.get("signal")} | ({str((manifest.get("clock") or {}).get("signal"))}
                                           if manifest.get("clock") else set())
    declared_rst = {str(r.get("signal")) for r in (manifest.get("resets") or [])
                    if r.get("signal")} | ({str((manifest.get("reset") or {}).get("signal"))}
                                           if manifest.get("reset") else set())
    found_clk = {c["signal"] for c in doc.get("clocks") or [] if c.get("signal")}
    found_rst = {r["signal"] for r in doc.get("resets") or [] if r.get("signal")}
    for s in sorted(found_clk - declared_clk):
        out.append(f"clock {s!r} drives flops but is not declared in design.json (clock/clocks)")
    for s in sorted(declared_clk - found_clk - {"None", ""}):
        out.append(f"declared clock {s!r} drives no flop in the elaborated RTL")
    for s in sorted(found_rst - declared_rst):
        out.append(f"reset {s!r} resets flops but is not declared in design.json (reset/resets)")
    for c in doc.get("clocks") or []:
        if c.get("kind") in ("gated", "derived"):
            out.append(f"clock domain {c['name']} is {c['kind']} inside the design; "
                       "declare it (derived: `source` + `divide_by`) or confirm it is out of scope")
    return out


def markdown(doc: dict[str, Any]) -> str:
    s = doc.get("summary") or {}
    lines = [
        "# Clock/reset domains and CDC",
        "",
        f"- **Flops:** {s.get('flops', 0)}  **Clock domains:** {s.get('clock_domains', 0)}  "
        f"**Resets:** {s.get('resets', 0)}  **Crossings:** {s.get('crossings', 0)} "
        f"(unsafe: {s.get('unsafe', 0)})",
        "",
        "Structural analysis of the flattened register graph "
        f"(RTL frontend: {(doc.get('frontend') or {}).get('name', 'yosys')}). It locates crossings; "
        "it does not prove metastability safety, data coherency or reset-domain ordering.",
        "",
        "## Clocks",
        "",
        "| Domain | Signal | Edge | Kind | Flops |",
        "|---|---|---|---|---:|",
    ]
    for c in doc.get("clocks") or []:
        lines.append(f"| `{c['name']}` | `{c.get('signal') or '-'}` | {c.get('edge') or '-'} | "
                     f"{c.get('kind')} | {c.get('flops')} |")
    lines += ["", "## Resets", "", "| Reset | Kind | Active | Clock domains | Flops |",
              "|---|---|---|---|---:|"]
    for r in doc.get("resets") or []:
        doms = ", ".join(f"{k} ({v})" for k, v in (r.get("domains") or {}).items())
        lines.append(f"| `{r['name']}` | {r['kind']} | {r['active']} | {doms} | {r['flops']} |")
    lines += ["", "## Crossings", ""]
    if doc.get("crossings"):
        lines += ["| ID | Class | Severity | From | To | Source | Destination | Width |",
                  "|---|---|---|---|---|---|---|---:|"]
        for x in doc["crossings"]:
            lines.append(f"| `{x['id']}` | {x['class']} | {x['severity']} | "
                         f"{', '.join(x['from_domains'])} | {x['to_domain']} | "
                         f"{', '.join(x['source'])} | {x['destination']} | {x['width']} |")
        lines += ["", "Classes: `two_flop_sync` / `multi_bit_sync` (synchronizer stages), `handshake_data` "
                  "(data captured under a synchronized strobe), `memory_crossing` (RAM written in one "
                  "domain, read in another), `related_clocks` (declared `related_to`), "
                  "`possible_sync_chain` (frontend-abstracted register that looks like a synchronizer: "
                  "confirm), `logic_before_sync` / `unsynchronized` (review: quasi-static or a bug)."]
    else:
        lines.append("No clock-domain crossings.")
    if doc.get("mismatches"):
        lines += ["", "## Declaration mismatches", ""]
        lines += [f"- {m}" for m in doc["mismatches"]]
    fe = doc.get("frontend") or {}
    if fe.get("cross_check") or fe.get("notes") or doc.get("blackboxes"):
        lines += ["", "## Frontend", "", f"- **RTL frontend:** {fe.get('name')}"]
        cc = fe.get("cross_check") or {}
        if cc:
            detail = cc.get("reason") or f"{cc.get('checked', 0)} registers compared"
            lines.append(f"- **Q3AFORMAL event-schedule cross-check:** {cc.get('status')} ({detail})")
            lines += [f"  - {m}" for m in cc.get("mismatches") or []]
        lines += [f"- {n}" for n in fe.get("notes") or []]
        if doc.get("blackboxes"):
            lines.append("- **Black boxes (no RTL; outputs unconstrained):** "
                         + ", ".join(f"`{b}`" for b in doc["blackboxes"]))
    lines += ["", "## Port domains", "", "| Port | Domains |", "|---|---|"]
    for name, doms in sorted((doc.get("signal_domains") or {}).items()):
        lines.append(f"| `{name}` | {', '.join(doms) or '-'} |")
    lines.append("")
    return "\n".join(lines)
