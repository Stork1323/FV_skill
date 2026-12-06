"""Q3AFORMAL backend.

One isolated Q3AFORMAL project is generated per contract property:

* ``project/src/fv_q3a_checker.sv`` holds only the target property, every
  environment assumption, the reset-model helper assumptions and the helper
  covers used for vacuity/reachability checks.  An unsupported construct in
  another property therefore cannot break this one.
* ``project/src/fv_q3a_top.sv`` is a wrapper top that instantiates the DUT with
  the contract parameters and the checker as a child instance (no ``bind``; the
  event-mask profile does not accept bind or standalone property files).
* ``project/fv_q3a.q3a`` is a version 2 manifest with the selected profile.

Profile selection is automatic: ``Q3A-P0-R0.9.1`` for single-clock synchronous
designs, ``Q3A-SAMPLED-VALUE-DEVELOPMENT`` when only ``$rose/$fell/$stable/...``
need it, and ``Q3A-FREE-EVENT-MASK-SYNTHESIS-DEVELOPMENT`` for asynchronous
resets, ``disable iff`` or several clocks.  The choice and the reasons are
recorded in each result.  If the installed build lacks the needed development
feature the property is reported ``ERROR`` with ``UNSUPPORTED_CONSTRUCT``.

Reset model.  Q3AFORMAL keeps the RTL initial state unconstrained and has no
initial-state construct (no ``initial`` blocks or declaration initialisers), so
a reset sequence cannot be imposed on frame 0.  The adapter therefore:

* adds one *monotonic reset* assumption per reset (once released, a reset stays
  released).  This is the SymbiYosys/Yosys ``reset_plan: initial_only``
  environment; their default ``free`` plan (reset may return later) is narrowed,
  and each result notes it, because a reset re-asserted in mid-operation is not
  explored here;
* checks assertions from the second sample (``$past(1'b1)`` history guard), so
  an unbounded ``PROVEN`` holds for every trace of the reference harness
  (sound over-approximation);
* searches covers, activation witnesses and assumption witnesses only after the
  reset has been active for ``reset_cycles`` samples (``(RST)[*N] ##[1:W] ...``),
  so ``COVERED``/``ASSUMED`` and non-vacuity are reset-rooted;
* re-checks a ``FAIL`` whose trace does not start with the reset sequence with a
  reset-rooted variant; if that variant passes, the result is ``BMC_PASS``
  (bounded evidence) rather than a spurious failure.

Statuses come only from strict JSON on stdout whose ``exit_code`` matches the
process exit code and the documented code for that status.  Anything else is
``ERROR``; there is no text fallback.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from fv_common import FvError, eprint, rel_to, sanitize, write_text

PROFILE_P0 = "Q3A-P0-R0.9.1"
PROFILE_P0_R010 = "Q3A-P0-R0.10"     # adds integral size casts (`W'(x)`, `$bits(x)'(y)`)
PROFILE_SAMPLED = "Q3A-SAMPLED-VALUE-DEVELOPMENT"
PROFILE_EVENT = "Q3A-FREE-EVENT-MASK-SYNTHESIS-DEVELOPMENT"
PROFILE_FEATURE = {
    PROFILE_SAMPLED: "Q3A_ENABLE_DEVELOPMENT_SAMPLED_VALUES",
    PROFILE_EVENT: "Q3A_ENABLE_DEVELOPMENT_EVENT_MASK",
}
PROVE_FAMILY = {PROFILE_P0: "prove", PROFILE_P0_R010: "prove", PROFILE_SAMPLED: "prove",
                PROFILE_EVENT: "events"}
# An integral size cast: `8'(x)`, `W'(x)`, `$bits(x)'(y)`; not `'{...}` or `signed'(x)`.
SIZE_CAST_RE = re.compile(r"(?:\b\d+|\b(?!signed\b|unsigned\b)[A-Za-z_][A-Za-z0-9_$]*|\))\s*'\s*\(")

PDR_MAX_DEPTH_LIMIT = 128
BMC_FRAMES_LIMIT = 10000
TIMEOUT_MS_LIMIT = 86_400_000
WINDOW_LIMIT = 256
ONE = "1'b1"
PAST1 = "$past(1'b1)"

TOP_MODULE = "fv_q3a_top"
CHECKER_MODULE = "fv_q3a_checker"
CHK_INST = "fv_q3a_chk"
DUT_INST = "fv_q3a_dut"

# Documented exit code for every status the commands we run can print.
EXIT_FOR_STATUS = {
    "PROVEN": 0, "FAIL": 0, "BOUNDED_FAIL": 0, "COVERED": 0, "UNREACHABLE": 0,
    "ACTIVATION_UNREACHABLE": 0, "ACTIVATION_REACHED": 0,
    "REVALIDATED": 0, "PROOF_REVALIDATED": 0,
    "BOUNDED_PASS": 1, "BOUNDED_COVER_MISS": 1, "BOUNDED_INCOMPLETE": 1,
    "BOUNDED_COMPLETE": 1, "UNKNOWN": 1, "TIMEOUT": 1, "RESOURCE_LIMIT": 1,
    "CANCELLED": 1, "INCONCLUSIVE": 1, "INCONSISTENT_MODEL_OR_ASSUMPTIONS": 1,
    "INCONSISTENT_ENVIRONMENT": 1,
    "SETUP_ERROR": 2, "ELABORATION_ERROR": 2, "UNSUPPORTED": 2, "REJECTED": 2,
    "ENGINE_ERROR": 3,
}
INCONCLUSIVE = {"UNKNOWN", "INCONCLUSIVE", "TIMEOUT", "RESOURCE_LIMIT", "CANCELLED"}
INCONSISTENT = {"INCONSISTENT_MODEL_OR_ASSUMPTIONS", "INCONSISTENT_ENVIRONMENT"}
BUDGET_EXHAUSTED = {"TIMEOUT", "RESOURCE_LIMIT", "CANCELLED"}
INPUT_REJECTED = {"SETUP_ERROR", "ELABORATION_ERROR", "UNSUPPORTED", "REJECTED"}
BOUNDED_NO_VIOLATION = {"BOUNDED_PASS", "BOUNDED_INCOMPLETE"}
# For an assertion, the event commands' BOUNDED_COMPLETE also means "no violation
# within the bound" (with complete boundary obligations).
ASSERT_NO_VIOLATION = BOUNDED_NO_VIOLATION | {"BOUNDED_COMPLETE"}
BOUNDED_NO_WITNESS = {"BOUNDED_COVER_MISS", "BOUNDED_COMPLETE"}
FAILED = {"FAIL", "BOUNDED_FAIL"}

SEQ_RE = re.compile(r"##|\[\*|\[=|\[->|\bthroughout\b|\bwithin\b|\bintersect\b|"
                    r"\bfirst_match\b|\band\b|\bor\b")
SAMPLED_RE = re.compile(r"\$(rose|fell|stable|changed|onehot0?|countones)\b")
ITEM_RE = re.compile(r"(?:\b([A-Za-z_][A-Za-z0-9_$]*)\s*:\s*)?\b(assert|assume|cover)\s+property\s*\(")


class Q3AConstructError(Exception):
    """Input the adapter cannot translate faithfully for Q3AFORMAL."""


# -- executable and version ---------------------------------------------------------------------

def resolve_executable(cfg: dict[str, Any] | None = None) -> str:
    """Same resolution as the frontend (fv_tools.executable): explicit path,
    search_paths / Q3AFORMAL_HOME, then PATH."""
    from fv_tools import executable
    cfg = dict(cfg or {})
    cfg["kind"] = "q3aformal"
    cfg.setdefault("executable", "q3aformal-sourcecheck")
    found = executable(cfg)
    if found:
        return found
    raise FvError(
        "BACKEND_UNAVAILABLE: Q3AFORMAL executable not found (tried "
        + repr(cfg.get("executable")) + ", q3aformal-sourcecheck, q3aformal in search_paths, "
        "Q3AFORMAL_HOME and PATH). Install Q3AFORMAL (python3 install.py from its release) and put "
        "q3aformal-sourcecheck or q3aformal on PATH, or set Q3AFORMAL_HOME or "
        "backends.q3aformal.executable/search_paths in formal/tools.json."
    )


def default_memory_mib(cfg: dict[str, Any]) -> int:
    """Memory budget of one q3aformal run.

    tools.json ``memory_mib`` (per run), else 60% of RAM shared by the runs that
    execute at the same time (``parallel_jobs``, set by the runner), at most 8 GiB.
    """
    if cfg.get("memory_mib"):
        return max(64, min(65536, int(cfg["memory_mib"])))
    try:
        ram = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
    except (ValueError, OSError, AttributeError):
        ram = 4096
    jobs = max(1, int(cfg.get("parallel_jobs") or 1))
    return max(1024, min(8192, int(ram * 0.6 / jobs)))


def available() -> bool:
    try:
        resolve_executable({})
        return True
    except FvError:
        return False


_VERSION_CACHE: dict[str, dict[str, Any]] = {}


def tool_version(exe: str) -> dict[str, Any]:
    """Full ``--version`` JSON plus the enabled development features."""
    if exe in _VERSION_CACHE:
        return _VERSION_CACHE[exe]
    res = _exec([exe, "--version"], Path.cwd(), 30)
    text = (res.get("stdout") or "").strip()
    try:
        obj = json.loads(text)
        if not isinstance(obj, dict):
            raise ValueError("not an object")
        parsed = True
    except Exception:
        obj = {"raw": text[:4000]}
        parsed = False
    features = sorted(set(re.findall(r"Q3A_ENABLE_DEVELOPMENT_[A-Z_]+",
                                     str(obj.get("build_configuration") or text))))
    info = {"json": obj, "parsed": parsed, "features": features,
            "returncode": res.get("returncode")}
    _VERSION_CACHE[exe] = info
    return info


# -- process execution --------------------------------------------------------------------------

def hard_memory_mib(memory_mib: int) -> int:
    """Adapter-side kill limit for a run given ``--memory-mib``: 25% plus 512 MiB above it."""
    return int(memory_mib * 1.25) + 512


def _group_rss_kb(pgid: int) -> int:
    """Resident memory (KiB) of every process in a process group; 0 if unknown."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pgid=,rss="], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    total = 0
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == str(pgid) and parts[1].isdigit():
            total += int(parts[1])
    return total


def _exec(argv: list[str], cwd: Path, timeout_s: float,
          memory_limit_mib: int | None = None) -> dict[str, Any]:
    """Run with stdout and stderr kept apart (stdout carries the JSON result).

    The tool runs in its own process group. On timeout the whole group is killed:
    `subprocess.run` kills only the direct child and then waits for the pipes, which a
    surviving solver process keeps open, so the budget could be overrun many times.
    Budgets use `time.monotonic()`, which does not advance while the host sleeps.

    With ``memory_limit_mib`` the group's resident memory is sampled every second and the
    group is killed above the limit: q3aformal does not honour ``--memory-mib`` in every
    phase, and one run has filled RAM and swap of the host (campaign issue P4).
    """
    started = time.monotonic()
    argv = [str(a) for a in argv]

    def _s(v: Any) -> str:
        return v.decode("utf-8", "replace") if isinstance(v, bytes) else (v or "")

    try:
        proc = subprocess.Popen(argv, cwd=str(cwd), text=True, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
    except OSError as exc:
        return {"argv": argv, "returncode": None, "stdout": "", "stderr": str(exc),
                "timed_out": False, "exec_error": str(exc),
                "elapsed_s": round(time.monotonic() - started, 3)}
    deadline = started + max(1.0, float(timeout_s))
    try:
        while True:
            left = deadline - time.monotonic()
            try:
                if left <= 0:
                    raise subprocess.TimeoutExpired(argv, timeout_s)
                out, err = proc.communicate(timeout=min(1.0, left) if memory_limit_mib else left)
                return {"argv": argv, "returncode": proc.returncode, "stdout": out or "",
                        "stderr": err or "", "timed_out": False,
                        "elapsed_s": round(time.monotonic() - started, 3)}
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline or not memory_limit_mib:
                    raise
                rss_mib = _group_rss_kb(proc.pid) // 1024
                if rss_mib > memory_limit_mib:
                    _kill_group(proc)
                    try:
                        out, err = proc.communicate(timeout=10)
                    except subprocess.TimeoutExpired as exc:
                        out, err = _s(exc.stdout), _s(exc.stderr)
                    return {"argv": argv, "returncode": None, "stdout": _s(out), "stderr": _s(err),
                            "timed_out": False, "memory_exceeded_mib": rss_mib,
                            "memory_limit_mib": memory_limit_mib,
                            "elapsed_s": round(time.monotonic() - started, 3)}
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired as exc:
            out, err = _s(exc.stdout), _s(exc.stderr)
        return {"argv": argv, "returncode": None, "stdout": _s(out),
                "stderr": _s(err), "timed_out": True,
                "elapsed_s": round(time.monotonic() - started, 3)}
    except BaseException:
        _kill_group(proc)
        raise


def _kill_group(proc: "subprocess.Popen[str]") -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError):
        try:
            proc.kill()
        except OSError:
            pass


def parse_result_json(stdout: str) -> tuple[dict[str, Any] | None, str]:
    """Strict: stdout must be exactly one JSON object with status and exit_code."""
    text = (stdout or "").strip()
    if not text:
        return None, "no JSON result on stdout"
    try:
        obj = json.loads(text)
    except Exception as exc:
        return None, f"stdout is not a single JSON document ({exc.__class__.__name__}: {exc})"
    if not isinstance(obj, dict):
        return None, "JSON result is not an object"
    if not isinstance(obj.get("status"), str) or not obj.get("status"):
        return None, "JSON result has no status"
    if not isinstance(obj.get("exit_code"), int) or isinstance(obj.get("exit_code"), bool):
        return None, "JSON result has no integer exit_code"
    return obj, ""


def classify(res: dict[str, Any]) -> tuple[str, dict[str, Any], str]:
    """(status, json, error) for a JSON-producing command, with consistency checks."""
    if res.get("timed_out"):
        return "TIMEOUT", {}, "process killed after the adapter timeout"
    if res.get("memory_exceeded_mib"):
        return "RESOURCE_LIMIT", {}, (f"process killed by the adapter at {res['memory_exceeded_mib']} MiB "
                                      f"resident (limit {res.get('memory_limit_mib')} MiB): q3aformal did "
                                      "not keep to its --memory-mib budget")
    if res.get("exec_error"):
        return "ERROR", {}, f"could not execute q3aformal: {res['exec_error']}"
    obj, err = parse_result_json(res.get("stdout") or "")
    rc = res.get("returncode")
    if obj is None:
        return "ERROR", {}, f"unparseable q3aformal output (exit {rc}): {err}"
    status = obj["status"].upper()
    if obj["exit_code"] != rc:
        return "ERROR", obj, (f"inconsistent q3aformal result: JSON exit_code {obj['exit_code']} "
                              f"but process exit {rc} (status {status})")
    if status not in EXIT_FOR_STATUS:
        return "ERROR", obj, f"unrecognised q3aformal status {status!r} (exit {rc})"
    if EXIT_FOR_STATUS[status] != rc:
        return "ERROR", obj, (f"inconsistent q3aformal result: status {status} must exit "
                              f"{EXIT_FOR_STATUS[status]} but exited {rc}")
    return status, obj, ""


# -- SystemVerilog text helpers ------------------------------------------------------------------

def _blank_comments(text: str) -> str:
    """Replace comments by spaces (same length, newlines kept), honouring strings."""
    out = list(text)
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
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


def _match_close(text: str, open_idx: int) -> int:
    """Index of the bracket closing the one at ``open_idx`` (or -1)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    stack: list[str] = []
    i = open_idx
    while i < len(text):
        c = text[i]
        if c == '"':
            j = i + 1
            while j < len(text) and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            i = j + 1
            continue
        if c in pairs:
            stack.append(pairs[c])
        elif c in ")]}":
            if not stack or stack[-1] != c:
                return -1
            stack.pop()
            if not stack:
                return i
        i += 1
    return -1


def _top_level_find(text: str, needles: tuple[str, ...]) -> tuple[int, str]:
    depth = 0
    i = 0
    while i < len(text):
        c = text[i]
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif depth == 0:
            for nd in needles:
                if text.startswith(nd, i):
                    return i, nd
        i += 1
    return -1, ""


def strip_outer_parens(text: str) -> str:
    t = text.strip()
    while t.startswith("(") and _match_close(t, 0) == len(t) - 1:
        t = t[1:-1].strip()
    return t


def split_property(inner: str) -> tuple[str | None, str | None, str]:
    """(clocking event, disable-iff expression, body) of a property spec."""
    s = inner.strip()
    clock = None
    disable = None
    if s.startswith("@"):
        j = s.find("(")
        k = _match_close(s, j) if j >= 0 else -1
        if k < 0:
            raise Q3AConstructError(f"unbalanced clocking event in property: {inner.strip()[:120]}")
        clock = " ".join(s[j + 1:k].split())
        s = s[k + 1:].strip()
    m = re.match(r"disable\s+iff\s*\(", s)
    if m:
        k = _match_close(s, m.end() - 1)
        if k < 0:
            raise Q3AConstructError(f"unbalanced disable iff in property: {inner.strip()[:120]}")
        disable = s[m.end():k].strip()
        s = s[k + 1:].strip()
    return clock, disable, s


def split_implication(body: str) -> tuple[str | None, str | None, str]:
    b = strip_outer_parens(body)
    idx, op = _top_level_find(b, ("|->", "|=>"))
    if idx < 0:
        return None, None, b
    return b[:idx].strip(), op, b[idx + 3:].strip()


def is_sequence(expr: str) -> bool:
    return bool(SEQ_RE.search(expr or ""))


def clock_parts(clock: str | None) -> tuple[str, str]:
    m = re.match(r"^\s*(posedge|negedge)?\s*([A-Za-z_][A-Za-z0-9_$.]*)\s*$", clock or "")
    if not m:
        return "posedge", (clock or "").strip()
    return (m.group(1) or "posedge"), m.group(2)


def parse_checker(text: str) -> dict[str, Any]:
    """Split the rendered SVA checker into header, declarations and property items."""
    clean = _blank_comments(text)
    m = re.search(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_$]*)\s*", clean)
    if not m:
        raise Q3AConstructError("SVA checker has no module declaration")
    pos = m.end()
    if clean.startswith("#", pos):
        j = clean.find("(", pos)
        pos = _match_close(clean, j) + 1
        if pos <= 0:
            raise Q3AConstructError("SVA checker parameter list is unbalanced")
    po = clean.find("(", pos)
    pc = _match_close(clean, po) if po >= 0 else -1
    if pc < 0:
        raise Q3AConstructError("SVA checker port list is unbalanced")
    semi = clean.find(";", pc)
    end = clean.find("endmodule", semi)
    if semi < 0 or end < 0:
        raise Q3AConstructError("SVA checker module is not terminated")
    header = clean[po + 1:pc].strip()
    ports: list[str] = []
    chunk_start = 0
    depth = 0
    for i, c in enumerate(header + ","):
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        elif c == "," and depth == 0:
            chunk = header[chunk_start:i]
            chunk_start = i + 1
            mm = re.search(r"([A-Za-z_][A-Za-z0-9_$]*)\s*(\[[^\]]*\]\s*)*$", chunk.strip())
            if mm:
                ports.append(mm.group(1))
    body_start = semi + 1
    body = clean[body_start:end]
    items: list[dict[str, Any]] = []
    residual: list[str] = []
    cursor = 0
    while True:
        im = ITEM_RE.search(body, cursor)
        if not im:
            break
        open_idx = im.end() - 1
        close = _match_close(body, open_idx)
        if close < 0:
            raise Q3AConstructError(f"unbalanced property near: {body[im.start():im.start() + 120]}")
        k = close + 1
        while k < len(body) and body[k].isspace():
            k += 1
        if body.startswith("else", k):
            # Skip the action statement up to its terminating ';' at depth 0.
            depth = 0
            j = k + 4
            while j < len(body):
                c = body[j]
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    depth -= 1
                elif c == ";" and depth == 0:
                    break
                j += 1
            stmt_end = j
            tail = body[k:stmt_end]
            if re.search(r"\bbegin\b", tail):
                e = re.search(r"\bend\b", body[stmt_end:])
                if e:
                    stmt_end = stmt_end + e.end() - 1
        else:
            stmt_end = body.find(";", k)
            if stmt_end < 0:
                raise Q3AConstructError("property item is not terminated by ';'")
        raw_before = text[body_start + max(0, im.start() - 400):body_start + im.start()]
        comments = re.findall(r"//([^\n]*)", raw_before)
        items.append({
            "label": im.group(1),
            "role": im.group(2),
            "inner": body[open_idx + 1:close],
            "comment": comments[-1].strip() if comments else "",
        })
        residual.append(body[cursor:im.start()])
        cursor = stmt_end + 1
    residual.append(body[cursor:])
    decls = "".join(residual)

    # Past-valid flops (`initial x = 1'b0; always @(clk) x <= 1'b1;`) cannot be
    # initialised in Q3AFORMAL; their meaning is the $past history guard.
    substitutions: dict[str, str] = {}
    for name in re.findall(r"\binitial\s+([A-Za-z_][A-Za-z0-9_$]*)\s*=\s*1'b0\s*;", decls):
        alw = re.search(r"\balways(?:_ff)?\s*@\s*\([^)]*\)\s*(?:begin\s*)?" + re.escape(name)
                        + r"\s*<=\s*1'b1\s*;(?:\s*end\b)?", decls)
        if not alw:
            continue
        decls = decls.replace(alw.group(0), "")
        decls = re.sub(r"\binitial\s+" + re.escape(name) + r"\s*=\s*1'b0\s*;", "", decls)
        decls = re.sub(r"\b(?:logic|reg|bit)\s+" + re.escape(name) + r"\s*;", "", decls)
        substitutions[name] = "$past(1'b1)"
    for it in items:
        for name, repl in substitutions.items():
            it["inner"] = re.sub(r"\b" + re.escape(name) + r"\b", repl, it["inner"])
    return {"module": m.group(1), "header": header, "ports": ports, "items": items,
            "decls": decls.strip(), "stmts": split_statements(decls), "substitutions": substitutions}


# -- checker declarations (spec models, history and helper registers) -----------------------------

_DECL_KW = ("logic", "reg", "wire", "bit", "int", "integer", "byte", "shortint", "longint")
_IDENT_RE = re.compile(r"(?<![\w$'])([A-Za-z_][A-Za-z0-9_$]*)")
_LITERAL_RE = re.compile(r"\d*\s*'\s*[sS]?[bodhBODH]\s*[0-9a-fA-FxzXZ_?]+|'[01xzXZ]")
_NOT_NAMES = _SV_KEYWORDS_EXTRA = {
    "module", "endmodule", "if", "else", "for", "case", "casez", "casex", "endcase", "default", "begin",
    "end", "assign", "always", "always_ff", "always_comb", "always_latch", "logic", "wire", "reg",
    "bit", "int", "integer", "signed", "unsigned", "initial", "posedge", "negedge", "or", "and",
    "not", "localparam", "parameter", "genvar", "generate", "endgenerate"}


def split_statements(text: str) -> list[str]:
    """Top-level module items of the checker body (comments already blanked)."""
    out: list[str] = []
    i, n = 0, len(text)
    while i < n:
        while i < n and text[i].isspace():
            i += 1
        if i >= n:
            break
        m = re.match(r"(always(?:_ff|_comb|_latch)?|initial)\b", text[i:])
        if m:
            j = i + m.end()
            if text[i + m.end():].lstrip().startswith("@"):
                k = text.index("@", j)
                po = text.find("(", k)
                j = _match_close(text, po) + 1
            rest = text[j:]
            bm = re.match(r"\s*begin\b", rest)
            if bm:
                depth, k = 0, j
                for tok in re.finditer(r"\b(begin|end)\b", text[j:]):
                    depth += 1 if tok.group(1) == "begin" else -1
                    if depth == 0:
                        k = j + tok.end()
                        break
                else:
                    raise Q3AConstructError("unbalanced begin/end in SVA checker declarations")
                out.append(text[i:k].strip())
                i = k
                continue
            # single statement (possibly if/else chain) up to the ';' at depth 0
            depth, k = 0, j
            while k < n:
                c = text[k]
                if c in "([{":
                    depth += 1
                elif c in ")]}":
                    depth -= 1
                elif c == ";" and depth == 0:
                    tail = text[k + 1:]
                    if re.match(r"\s*else\b", tail):
                        k += 1
                        continue
                    break
                k += 1
            out.append(text[i:k + 1].strip())
            i = k + 1
            continue
        k = text.find(";", i)
        if k < 0:
            if text[i:].strip():
                out.append(text[i:].strip())
            break
        out.append(text[i:k + 1].strip())
        i = k + 1
    return [s for s in out if s]


def _idents(text: str) -> set[str]:
    clean = _LITERAL_RE.sub(" ", text)
    return {x for x in _IDENT_RE.findall(clean) if x not in _NOT_NAMES}


def stmt_defs(stmt: str) -> set[str]:
    s = stmt.strip()
    head = s.split(None, 1)[0] if s else ""
    if head in _DECL_KW:
        body = re.sub(r"\[[^\]]*\]", " ", s[len(head):].rstrip(";"))
        body = re.sub(r"\b(signed|unsigned)\b", " ", body)
        names = set()
        for part in body.split(","):
            mm = re.match(r"\s*([A-Za-z_][A-Za-z0-9_$]*)", part)
            if mm:
                names.add(mm.group(1))
        return names
    if head == "assign" or head.startswith("always") or head == "initial":
        return set(re.findall(r"([A-Za-z_][A-Za-z0-9_$]*)\s*(?:\[[^\]]*\]\s*)*<?=(?!=)", s))
    return set()


def slice_statements(stmts: list[str], used_text: str) -> list[str]:
    """Declarations and logic needed by ``used_text`` (transitively)."""
    need = _idents(used_text)
    keep = [False] * len(stmts)
    defs = [stmt_defs(s) for s in stmts]
    changed = True
    while changed:
        changed = False
        for i, s in enumerate(stmts):
            if not keep[i] and defs[i] & need:
                keep[i] = True
                need |= _idents(s)
                changed = True
    return [s for i, s in enumerate(stmts) if keep[i]]


def drop_initials(stmts: list[str], reset_signals: list[str]) -> tuple[list[str], list[str]]:
    """Remove `initial x = v;` (Q3AFORMAL has no initial-state construct).

    Allowed when x is a reset register (its process has an async reset or an
    `if` on a reset signal) or a sampled register whose next value does not
    depend on itself; such registers start unconstrained like RTL state and the
    reset prefix of witnesses determines them.  Anything else would change
    meaning and is refused.
    """
    kept: list[str] = []
    dropped: list[str] = []
    for s in stmts:
        if not s.startswith("initial"):
            kept.append(s)
            continue
        mm = re.match(r"initial\s+([A-Za-z_][A-Za-z0-9_$]*)\s*=\s*[^;]+;$", s)
        if not mm:
            raise Q3AConstructError("UNSUPPORTED_CONSTRUCT: initial block in the SVA checker/spec-model "
                                    f"logic: {s[:120]}")
        dropped.append(mm.group(1))
    for name in dropped:
        procs = [s for s in kept if s.startswith("always") and name in stmt_defs(s)]
        if not procs:
            raise Q3AConstructError(f"UNSUPPORTED_CONSTRUCT: checker register {name} only has an initial "
                                    "value; Q3AFORMAL has no initial-state construct")
        for s in procs:
            sens = re.match(r"always\w*\s*@\s*\(([^)]*)\)", s)
            async_rst = bool(sens and re.search(r"\bor\b|,", sens.group(1)))
            rst_if = any(re.search(r"\bif\s*\([^)]*\b" + re.escape(r) + r"\b", s) for r in reset_signals)
            rhs = " ".join(re.findall(re.escape(name) + r"\s*(?:\[[^\]]*\]\s*)*<=\s*([^;]+);", s))
            if not (async_rst or rst_if) and name in _idents(rhs):
                raise Q3AConstructError(
                    f"UNSUPPORTED_CONSTRUCT: checker register {name} depends on its own initial value and "
                    "has no reset; Q3AFORMAL has no initial-state construct")
    return kept, dropped


def find_target(items: list[dict[str, Any]], pid: str) -> dict[str, Any] | None:
    base = "fv_" + sanitize(pid).lower()
    labelled = [it for it in items if it.get("label")
                and (it["label"] == base or re.fullmatch(re.escape(base) + r"_\d+", it["label"]))]
    if len(labelled) == 1:
        return labelled[0]
    by_comment = [it for it in (labelled or items)
                  if re.search(r"(^|\s)" + re.escape(pid) + r"(\s|$|:|\[)", it.get("comment") or "")]
    if len(by_comment) >= 1:
        return by_comment[0]
    exact = [it for it in labelled if it["label"] == base]
    return exact[0] if exact else None


# -- design facts ---------------------------------------------------------------------------------

_SV_KEYWORDS = {"module", "endmodule", "if", "else", "for", "case", "begin", "end", "assign", "always",
                "always_ff", "always_comb", "always_latch", "logic", "wire", "reg", "input", "output",
                "inout", "parameter", "localparam", "generate", "function", "task", "return", "typedef",
                "assert", "assume", "cover", "property", "sequence", "initial", "int", "bit", "integer"}


def prune_sources(paths: list[Path], top: str) -> tuple[list[Path], list[Path]]:
    """Keep only sources for the modules reachable from ``top`` (block-level targets).

    A file list for a whole IP often contains modules the target never
    instantiates; they only add parse risk.  Files that declare no module
    (packages, headers, macro files) are always kept, in order.  If ``top`` is
    not declared anywhere, everything is kept.
    """
    decl: dict[str, Path] = {}
    texts: dict[Path, str] = {}
    for p in paths:
        txt = _blank_comments(p.read_text(encoding="utf-8", errors="replace"))
        texts[p] = txt
        for m in re.finditer(r"\b(?:module|interface)\s+(?:automatic\s+|static\s+)?([A-Za-z_][A-Za-z0-9_$]*)", txt):
            decl.setdefault(m.group(1), p)
    if top not in decl:
        return list(paths), []
    need_files: set[Path] = set()
    todo = [top]
    seen: set[str] = set()
    while todo:
        name = todo.pop()
        if name in seen or name not in decl:
            continue
        seen.add(name)
        f = decl[name]
        need_files.add(f)
        body = texts[f]
        for other in decl:
            if other not in seen and other not in _SV_KEYWORDS and \
                    re.search(r"\b" + re.escape(other) + r"\b\s*(?:#\s*\(|[A-Za-z_][A-Za-z0-9_$]*\s*(?:\[[^\]]*\]\s*)*\()",
                              body):
                todo.append(other)
    kept, pruned = [], []
    for p in paths:
        declares = [n for n, f in decl.items() if f == p]
        (kept if (p in need_files or not declares) else pruned).append(p)
    return kept, pruned


def _ports(harness: dict[str, Any]) -> list[dict[str, Any]]:
    return list((harness.get("interface") or {}).get("ports") or [])


def _clock_signals(design: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for c in design.get("clocks") or []:
        s = str(c.get("signal") or c.get("name") or "").strip()
        if s and s not in out:
            out.append(s)
    s = str((design.get("clock") or {}).get("signal") or "").strip()
    if s and s not in out:
        out.append(s)
    return out


def clock_edges(entries: list[dict[str, Any]] | None) -> dict[str, str]:
    """Clock signal -> sampling edge for generated reset helpers.

    A signal listed with both edges (``clk`` and ``clk@negedge``) keeps
    ``posedge``: the reset rules only need one edge of that signal, and q3a
    builds before 30c83ebb reject properties clocked on a falling edge.
    """
    out: dict[str, str] = {}
    for c in entries or []:
        sig = str(c.get("signal") or c.get("name") or "")
        if sig and out.get(sig) != "posedge":
            out[sig] = str(c.get("edge") or "posedge")
    return out


def reset_specs(harness: dict[str, Any], prop: dict[str, Any]) -> list[dict[str, Any]]:
    """Resets with their own clock, cycles and release_after (as signal names)."""
    design = harness.get("design") or {}
    inputs = {p["name"] for p in _ports(harness) if p.get("direction") == "input"}
    clock_by_name = {str(c.get("name")): str(c.get("signal") or c.get("name"))
                     for c in (design.get("clock_entries") or design.get("clocks") or []) if c.get("name")}
    edge_by_clock = clock_edges(design.get("clock_entries") or design.get("clocks"))
    edge_by_name = {str(c.get("name")): str(c.get("edge") or "posedge")
                    for c in (design.get("clock_entries") or design.get("clocks") or []) if c.get("name")}
    default_clock = str((design.get("clock") or {}).get("signal") or "")
    default_cycles = int(design.get("reset_cycles") or (design.get("reset") or {}).get("cycles") or 2)
    by_name = {str(r.get("name")): r for r in design.get("resets") or [] if r.get("name")}
    raw: list[dict[str, Any]] = []
    for r in design.get("reset_entries") or []:
        merged = dict(by_name.get(str(r.get("name")), {}))
        merged.update({k: v for k, v in r.items() if v not in (None, "", [])})
        raw.append(merged)
    if not raw:
        raw.extend(design.get("resets") or [])
    if not raw and design.get("reset"):
        raw.append(design["reset"])
    if prop.get("reset_signal") and all(str(r.get("signal")) != str(prop["reset_signal"]) for r in raw):
        raw.append({"signal": prop["reset_signal"], "active": prop.get("reset_active"),
                    "cycles": prop.get("reset_cycles"), "clock": prop.get("clock_signal")})
    sig_by_name = {str(r.get("name")): str(r.get("signal")) for r in raw if r.get("name")}
    out: list[dict[str, Any]] = []
    for r in raw:
        sig = str(r.get("signal") or "").strip()
        if not sig or sig not in inputs or any(o["signal"] == sig for o in out):
            continue
        active = "high" if str(r.get("active") or "low").lower() in ("high", "1", "true") else "low"
        clk_ref = str(r.get("clock_signal") or r.get("clock") or "")
        clk = clock_by_name.get(clk_ref, clk_ref) or default_clock
        after = r.get("release_after") or []
        after = [after] if isinstance(after, str) else list(after)
        out.append({"name": str(r.get("name") or sig), "signal": sig, "active": active,
                    "cycles": max(1, int(r.get("cycles") or default_cycles)),
                    "clock": clk, "edge": str(r.get("clock_edge") or edge_by_name.get(clk_ref)
                                or edge_by_clock.get(clk, "posedge")),
                    "kind": str(r.get("kind") or ""),
                    "release_after": [sig_by_name.get(str(a), str(a)) for a in after]})
    signals = {o["signal"] for o in out}
    for o in out:
        missing = [a for a in o["release_after"] if a not in signals]
        if missing:
            raise Q3AConstructError(f"reset {o['name']}: release_after names unknown reset(s) "
                                    + ", ".join(missing))
        o["release_after"] = [a for a in o["release_after"] if a != o["signal"]]
    # Prefix hold (in check-clock samples): own cycles, and released only after
    # every reset it waits for.
    hold = {o["signal"]: o["cycles"] for o in out}
    for _ in range(len(out) + 1):
        changed = False
        for o in out:
            need = max([o["cycles"]] + [hold[a] + 1 for a in o["release_after"]])
            if need != hold[o["signal"]]:
                hold[o["signal"]], changed = need, True
        if not changed:
            break
    else:
        raise Q3AConstructError("reset release_after relations form a cycle")
    for o in out:
        o["hold"] = hold[o["signal"]]
    return out


def _active_expr(r: dict[str, Any]) -> str:
    return f"({r['signal']})" if r["active"] == "high" else f"(!{r['signal']})"


def _inactive_expr(r: dict[str, Any]) -> str:
    return f"(!{r['signal']})" if r["active"] == "high" else f"({r['signal']})"


_ENUM_TYPEDEF_RE = re.compile(r"\btypedef\s+enum\b[^{;]*\{[^}]*\}\s*([A-Za-z_][A-Za-z0-9_$]*)\s*;")
_PACKAGE_RE = re.compile(r"\bpackage\s+(?:automatic\s+|static\s+)?([A-Za-z_][A-Za-z0-9_$]*)\s*;(.*?)\bendpackage\b",
                         re.S)


def enum_port_casts(dut_text: str, top: str) -> dict[str, str]:
    """Input ports of ``top`` declared with a package enum type -> the qualified type.

    SystemVerilog accepts only a value of the same enum type (or a cast) on an enum port,
    and q3aformal enforces it ("enum input port ... requires an actual of the same enum
    type"), so the generated wrapper, whose ports are plain ``logic``, connects these
    ports through a cast. Enum types declared inside the DUT module cannot be named from
    the wrapper and are left as they are.
    """
    clean = _blank_comments(dut_text)
    in_pkg: dict[str, str] = {}
    for m in _PACKAGE_RE.finditer(clean):
        for t in _ENUM_TYPEDEF_RE.findall(m.group(2)):
            in_pkg.setdefault(t, f"{m.group(1)}::{t}")
    if not in_pkg:
        return {}
    m = re.search(r"\bmodule\s+(?:automatic\s+|static\s+)?" + re.escape(top) + r"\b", clean)
    if not m:
        return {}
    # The ANSI header ends at the first ';' after the port list's closing parenthesis.
    i, depth, seen = m.end(), 0, False
    while i < len(clean):
        ch = clean[i]
        if ch == "(":
            depth, seen = depth + 1, True
        elif ch == ")":
            depth -= 1
        elif ch == ";" and depth == 0 and seen:
            break
        i += 1
    header = clean[m.end():i]
    out: dict[str, str] = {}
    decl = re.compile(r"\binput\s+(?:var\s+|wire\s+)?(?:([A-Za-z_][A-Za-z0-9_$]*)::)?([A-Za-z_][A-Za-z0-9_$]*)"
                      r"\s*((?:\[[^\]]*\]\s*)*)([A-Za-z_][A-Za-z0-9_$]*)")
    for d in decl.finditer(header):
        pkg, typ, _dims, name = d.groups()
        if typ in in_pkg and (pkg is None or in_pkg[typ].startswith(pkg + "::")):
            out[name] = in_pkg[typ]
    return out


def choose_profile(cfg: dict[str, Any], dut_text: str, checker_text: str,
                   design: dict[str, Any], version: dict[str, Any],
                   wrapper_casts: bool = False) -> tuple[str, list[str]]:
    clean_dut = _blank_comments(dut_text)
    clean_chk = _blank_comments(checker_text)
    event_reasons: list[str] = []
    rtl_clocks: set[str] = set()
    for ev in re.findall(r"\balways(?:_ff|_latch)?\s*@\s*\(([^)]*)\)", clean_dut):
        if re.search(r"\bnegedge\b|\bor\b|,", ev):
            if "asynchronous reset / multi-signal event list in RTL" not in event_reasons:
                event_reasons.append("asynchronous reset / multi-signal event list in RTL")
        first = re.search(r"\b(?:posedge|negedge)\s+([A-Za-z_][A-Za-z0-9_$]*)", ev)
        if first:
            rtl_clocks.add(first.group(1))
    if len(rtl_clocks) > 1:
        event_reasons.append("multiple clocks in RTL (" + ", ".join(sorted(rtl_clocks)) + ")")
    if len(_clock_signals(design)) > 1:
        event_reasons.append("multiple clock domains declared")
    for ev in re.findall(r"\balways(?:_ff|_latch)?\s*@\s*\(([^)]*)\)", clean_chk):
        if re.search(r"\bnegedge\b|\bor\b|,", ev):
            if "asynchronous reset in checker / spec-model logic" not in event_reasons:
                event_reasons.append("asynchronous reset in checker / spec-model logic")
    prop_clocks = {" ".join(c.split()) for c in re.findall(r"property\s*\(\s*@\s*\(([^)]*)\)", clean_chk)}
    if len(prop_clocks) > 1:
        event_reasons.append("properties or assumptions sampled on several clocks")
    if re.search(r"\bdisable\s+iff\b", clean_chk):
        event_reasons.append("disable iff")
    sampled = bool(SAMPLED_RE.search(clean_chk))
    configured = str(cfg.get("profile") or PROFILE_P0)
    if cfg.get("profile_auto") is False:
        chosen, reasons = configured, [f"profile forced by tools.json ({configured}); auto selection disabled"]
    elif event_reasons:
        chosen, reasons = PROFILE_EVENT, event_reasons
    elif configured == PROFILE_EVENT:
        chosen, reasons = PROFILE_EVENT, ["configured in tools.json"]
    elif sampled:
        chosen, reasons = PROFILE_SAMPLED, ["sampled-value functions ($rose/$fell/$stable/...)"]
    else:
        chosen, reasons = (configured if configured in PROVE_FAMILY else PROFILE_P0), \
            ["single-clock synchronous design; baseline profile"]
    casts = SIZE_CAST_RE.search(clean_dut + "\n" + clean_chk)
    if cfg.get("profile_auto") is not False and (casts or wrapper_casts):
        # Q3A-P0-R0.9.1 and the sampled-value profile reject integral size casts
        # ("integral size casts require Q3A-P0-R0.10 or a supporting development profile");
        # R0.10 and the event-mask profile accept them.
        why = ("integral size casts in RTL" if casts else
               "enum casts on the generated wrapper's connections to enum-typed ports")
        if chosen == PROFILE_P0:
            chosen, reasons = PROFILE_P0_R010, reasons + [f"{why} (needs R0.10)"]
        elif chosen == PROFILE_SAMPLED:
            chosen, reasons = PROFILE_EVENT, reasons + [
                f"{why}: the sampled-value profile rejects them, the "
                "event-mask profile supports both"]
    if chosen not in PROVE_FAMILY:
        raise Q3AConstructError(f"UNSUPPORTED_CONSTRUCT: profile {chosen!r} is not supported by the adapter")
    feature = PROFILE_FEATURE.get(chosen)
    if feature and version.get("parsed") and feature not in version.get("features", []):
        raise Q3AConstructError(
            f"UNSUPPORTED_CONSTRUCT: this design needs profile {chosen} ("
            + "; ".join(reasons) + f") but the installed Q3AFORMAL build lacks {feature}")
    return chosen, reasons


# -- project generation ---------------------------------------------------------------------------

def _decl(port: dict[str, Any], direction: str | None) -> str:
    dims = " ".join(port.get("dims") or [])
    signed = " signed" if port.get("signed") else ""
    head = f"{direction} " if direction else ""
    return f"{head}logic{signed} {dims + ' ' if dims else ''}{port['name']}"


def _param_override(design: dict[str, Any]) -> str:
    params = design.get("parameters") or {}
    pairs = []
    for name, value in params.items():
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_$]*$", str(name)):
            raise Q3AConstructError(f"parameter name {name!r} is not a simple identifier")
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise Q3AConstructError(f"parameter {name} has unsupported value {value!r}")
        text = str(value)
        if isinstance(value, str) and (";" in text or "\n" in text):
            raise Q3AConstructError(f"parameter {name} value {value!r} is not a constant expression")
        pairs.append(f".{name}({text})")
    return f" #({', '.join(pairs)})" if pairs else ""


def wrapper_text(harness: dict[str, Any], checker_ports: list[str],
                 extra_inputs: list[str] | None = None, oracle_inputs: list[str] | None = None,
                 casts: dict[str, str] | None = None) -> str:
    design = harness.get("design") or {}
    ports = _ports(harness)
    for p in ports:
        if p.get("unpacked_dims"):
            raise Q3AConstructError(f"UNSUPPORTED_CONSTRUCT: port {p['name']} has unpacked dimensions")
        if p.get("direction") not in ("input", "output"):
            raise Q3AConstructError(f"UNSUPPORTED_CONSTRUCT: port {p['name']} direction {p.get('direction')!r}")
    names = {p["name"] for p in ports}
    oracle = set(oracle_inputs or [])
    missing = [n for n in checker_ports if n not in names and n not in oracle]
    if missing:
        raise Q3AConstructError("SVA checker ports are not DUT ports: " + ", ".join(missing))
    extra_inputs = list(extra_inputs or []) + [n for n in checker_ports if n not in names
                                               and n not in (extra_inputs or [])]
    checker_ports = [n for n in checker_ports if n in names]
    ins = [p for p in ports if p.get("direction") == "input"]
    outs = [p for p in ports if p.get("direction") == "output"]
    lines = ["// Generated by formal-sva/fv_q3aformal.py: Q3AFORMAL wrapper top.",
             f"module {TOP_MODULE} ("]
    decls = ["  " + _decl(p, "input") for p in ins]
    decls += [f"  input logic {n}  // free oracle input used by the adapter's auxiliary logic"
              for n in extra_inputs or []]
    lines.append(",\n".join(decls))
    lines.append(");")
    for p in outs:
        lines.append("  " + _decl(p, None) + ";")
    casts = casts or {}
    conns = ", ".join(f".{p['name']}({casts[p['name']]}'({p['name']}))"
                      if p.get("direction") == "input" and p["name"] in casts
                      else f".{p['name']}({p['name']})" for p in ports)
    lines.append(f"  {design['top']}{_param_override(design)} {DUT_INST} ({conns});")
    cconns = ", ".join(f".{n}({n})" for n in list(checker_ports) + list(extra_inputs or []))
    lines.append(f"  {CHECKER_MODULE} {CHK_INST} ({cconns});")
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


def _item_text(label: str, role: str, clock: str | None, disable: str | None, body: str) -> str:
    spec = (f"@({clock}) " if clock else "") + (f"disable iff ({disable}) " if disable else "") + body
    return f"  {label}: {role} property ({spec});"


def _after(disable: str | None, expr: str) -> str:
    conds = [f"!({disable})"] if disable else []
    if is_sequence(expr):
        return f"({' && '.join(conds)}) ##0 ({expr})" if conds else f"({expr})"
    return "(" + " && ".join(conds + [f"({expr})"]) + ")"


_SEQ_DELAY = re.compile(r"##\s*(?:\[\s*(\d+)\s*:\s*(\d+|\$)\s*\]|(\d+))")
_SEQ_REPEAT = re.compile(r"\[\s*(?:\*|=|->)\s*(\d+)\s*(?::\s*(\d+|\$)\s*)?\]")


def seq_span(expr: str) -> int | None:
    """Upper bound of the sample offset spanned by a sequence (0 for a boolean).

    Every delay and repetition is added, so ``or``/``and`` branches are over-counted;
    the result is a safe bound for the tool's final-offset limit. ``None`` when a
    delay or repetition is unbounded (``$``).
    """
    span = 0
    for m in _SEQ_DELAY.finditer(expr):
        hi = m.group(2) or m.group(3)
        if hi == "$":
            return None
        span += int(hi)
    for m in _SEQ_REPEAT.finditer(expr):
        hi = m.group(2) or m.group(1)
        if hi == "$":
            return None
        span += max(0, int(hi) - 1)
    return span


def toggle_name(clock_sig: str) -> str:
    return "fv_q3a_tg_" + sanitize(clock_sig).lower()


def reset_prefix(resets: list[dict[str, Any]], prop_clock: str, window: int) -> str:
    """Per-domain reset prefix as a sequence sampled on ``prop_clock``.

    Element k (one property-clock sample) requires every reset r with
    ``k < cycles_r`` to be active and, when r belongs to another clock, an edge of
    that clock since the previous property sample (observed as a change of a
    free-running toggle flop in r's clock -- a change is independent of the
    flop's unconstrained initial value).  With the monotonic reset assumption
    this means every domain saw its own ``cycles`` edges with its reset held
    active.  The scenario follows within ``window`` samples.
    """
    if not resets:
        return ""
    by_sig = {r["signal"]: r for r in resets}
    elems = []
    for k in range(max(r.get("hold", r["cycles"]) for r in resets)):
        conds = []
        for r in resets:
            if k < r.get("hold", r["cycles"]):
                conds.append(_active_expr(r))
                if k < r["cycles"] and r["clock"] and r["clock"] != prop_clock:
                    tg = toggle_name(r["clock"])
                    conds.append(f"($past({tg}) != {tg})")
                if k == r.get("hold", r["cycles"]) - 1:
                    # released only after every reset it waits for
                    conds.extend(_inactive_expr(by_sig[a]) for a in r.get("release_after") or [])
        elems.append("(" + " && ".join(dict.fromkeys(conds)) + ")")
    return " ##1 ".join(elems) + f" ##[0:{window}] "


def parse_cross_domain(body: str, src_clock: str) -> dict[str, Any] | None:
    """``T |=> @(posedge DST) ##[a:b] R`` (the renderer's cross-domain response)."""
    if "@" not in body:
        return None
    ante, op, cons = split_implication(body)
    if ante is None or "@" in ante:
        raise Q3AConstructError("UNSUPPORTED_CONSTRUCT: multi-clock property outside the cross-domain "
                                f"response form `T |=> @(posedge DST) ##[a:b] R`: {body[:160]}")
    cons = strip_outer_parens(cons)
    m = re.match(r"^@\s*\(", cons)
    if not m or op != "|=>":
        raise Q3AConstructError("UNSUPPORTED_CONSTRUCT: only `|=> @(clock)` clock switches are supported "
                                f"for cross-domain properties: {body[:160]}")
    k = _match_close(cons, m.end() - 1)
    dst_clock = " ".join(cons[m.end():k].split())
    rest = cons[k + 1:].strip()
    lo = hi = 0
    rm = re.match(r"^##\s*\[\s*(\d+)\s*:\s*(\d+)\s*\]\s*(.*)$", rest, re.S) or \
        re.match(r"^##\s*(\d+)\s*()(.*)$", rest, re.S)
    if rm:
        lo = int(rm.group(1))
        hi = int(rm.group(2)) if rm.group(2) else lo
        rest = rm.group(3).strip()
    if "@" in rest or "$past" in ante or re.search(r"\$\w+", ante) or is_sequence(ante):
        raise Q3AConstructError("UNSUPPORTED_CONSTRUCT: cross-domain trigger must be a same-sample Boolean "
                                f"expression without system functions: {ante[:120]}")
    if hi < lo:
        raise Q3AConstructError(f"UNSUPPORTED_CONSTRUCT: empty response window ##[{lo}:{hi}]")
    return {"trigger": strip_outer_parens(ante), "dst_clock": dst_clock, "lo": lo, "hi": hi,
            "response": rest, "src_clock": src_clock}


def build_helpers(target: dict[str, Any], resets: list[dict[str, Any]], n_cycles: int,
                  window: int, design: dict[str, Any], reset_model: str,
                  pulse_guard: bool = False) -> dict[str, Any]:
    """Target variant and helper items for one property (labels -> text)."""
    clock, disable, body = split_property(target["inner"])
    if not clock:
        raise Q3AConstructError("UNSUPPORTED_CONSTRUCT: property has no clocking event "
                                "(default clocking is not supported)")
    role = target["role"]
    xdom = parse_cross_domain(body, clock)
    if xdom and role != "assert":
        raise Q3AConstructError(f"UNSUPPORTED_CONSTRUCT: multi-clock {role} property")
    ante, op, cons = (xdom["trigger"], "|=>", None) if xdom else split_implication(body)

    def rooted(expr: str, on_clock: str) -> str:
        return reset_prefix(resets, clock_parts(on_clock)[1], window) + _after(disable, expr)

    items: dict[str, str] = {}
    helpers: dict[str, str] = {}
    aux: list[str] = []
    aux_pulse: list[str] = []
    extra_ports: list[str] = []
    if reset_model == "monotonic":
        # Sample the monotonic-reset rules on every clock: a domain whose own
        # clock stops would otherwise leave its reset unconstrained while other
        # domains keep running.
        edges = clock_edges(design.get("clocks"))
        clocks: list[str] = []
        for c in [r.get("clock") for r in resets] + ([] if not pulse_guard else _clock_signals(design)) \
                + [clock_parts(clock)[1]] + ([clock_parts(xdom["dst_clock"])[1]] if xdom else []):
            if c and c not in clocks:
                clocks.append(c)
        if not pulse_guard:
            clocks = [c for c in clocks if any(r.get("clock") == c for r in resets)] or clocks[:1]
        by_sig = {r["signal"]: r for r in resets}
        for i, r in enumerate(resets):
            for a in r.get("release_after") or []:
                # R is released (at an edge of its clock) only after A was released.
                tag = f"{i}_{sanitize(a).lower()}"
                if pulse_guard:
                    # once R was released (sticky flop), A stays released, on every clock
                    for j, c in enumerate(clocks):
                        helpers[f"fv_q3a_rst_order_{tag}_{j}"] = _item_text(
                            f"fv_q3a_rst_order_{tag}_{j}", "assume", f"{edges.get(c, 'posedge')} {c}", None,
                            f"fv_q3a_rl_{i} |-> {_inactive_expr(by_sig[a])}")
                else:
                    helpers[f"fv_q3a_rst_order_{tag}"] = _item_text(
                        f"fv_q3a_rst_order_{tag}", "assume",
                        f"{r.get('edge') or 'posedge'} {r.get('clock') or clocks[0]}", None,
                        f"{_inactive_expr(r)} |-> {_inactive_expr(by_sig[a])}")
        for i, r in enumerate(resets):
            sig = r["signal"]
            if not pulse_guard:
                c = r.get("clock") or clocks[0]
                e = (r.get("edge") if r.get("clock") else None) or edges.get(c, "posedge")
                helpers[f"fv_q3a_rst_mono_{i}"] = _item_text(
                    f"fv_q3a_rst_mono_{i}", "assume", f"{e} {c}", None,
                    f"$past({_inactive_expr(r)}) |-> {_inactive_expr(r)}")
                continue
            # Event-mask: resets may change on global steps without any clock edge,
            # so sampling the reset is not enough.  L_i is set asynchronously while
            # the reset is released and never cleared ("released once"); P_i loads
            # L_i asynchronously whenever the reset is asserted, so it records a
            # re-assertion even if no clock samples the pulse.  Both are checked on
            # every clock.  Unconstrained initial values only remove traces whose
            # twins with L_i = P_i = 0 remain.
            c0 = r.get("clock") or clocks[0]
            e0 = (r.get("edge") if r.get("clock") else None) or edges.get(c0, "posedge")
            rel_ev, rel_cond = (f"negedge {sig}", f"!{sig}") if r["active"] == "high" else (f"posedge {sig}", sig)
            act_ev, act_cond = (f"posedge {sig}", sig) if r["active"] == "high" else (f"negedge {sig}", f"!{sig}")
            lf, pf = f"fv_q3a_rl_{i}", f"fv_q3a_ra_{i}"
            aux_pulse += [f"  logic {lf}, {pf};",
                          f"  always_ff @({e0} {c0} or {rel_ev}) if ({rel_cond}) {lf} <= 1'b1; else {lf} <= {lf};",
                          f"  always_ff @({e0} {c0} or {act_ev}) if ({act_cond}) {pf} <= {lf}; else {pf} <= {pf};"]
            for j, c in enumerate(clocks):
                edge = edges.get(c, "posedge")
                helpers[f"fv_q3a_rst_mono_{i}_{j}"] = _item_text(
                    f"fv_q3a_rst_mono_{i}_{j}", "assume", f"{edge} {c}", None,
                    f"{lf} |-> {_inactive_expr(r)}")
                helpers[f"fv_q3a_rst_pulse_{i}_{j}"] = _item_text(
                    f"fv_q3a_rst_pulse_{i}_{j}", "assume", f"{edge} {c}", None, f"!{pf}")
    label = target["label"]
    check_clock = clock
    if xdom:
        # The tool rejects multi-clock sequences, so the cross-domain window is
        # encoded with per-clock flops: a free oracle input picks attempts at
        # source edges where the trigger holds (and neither reset is active);
        # each pick toggles a source flop; the destination domain sees the toggle
        # at its first edge strictly after the source edge (same-step edges use
        # the common pre-state) and checks the window from there.  Attempts that
        # cancel pairwise in one destination interval are covered by picking
        # just one of them.
        src, dst = xdom["src_clock"], xdom["dst_clock"]
        dis = f" && !({disable})" if disable else ""
        fire = f"(fv_q3a_pick && ({xdom['trigger']}){dis})"
        aux += ["  logic fv_q3a_xd_src, fv_q3a_xd_dst;",
                f"  always_ff @({src}) fv_q3a_xd_src <= fv_q3a_xd_src ^ {fire};",
                f"  always_ff @({dst}) fv_q3a_xd_dst <= fv_q3a_xd_src;"]
        extra_ports.append("fv_q3a_pick")
        # A reset asserted after the trigger but before the first destination edge
        # cancels the attempt (disable iff only covers the destination-side
        # window).  xq_k is cleared when an attempt fires and set
        # asynchronously by any later assertion of reset k.
        cancels = []
        for k, r in enumerate(resets):
            sig = r["signal"]
            ev, cond = (f"posedge {sig}", sig) if r["active"] == "high" else (f"negedge {sig}", f"!{sig}")
            aux += [f"  logic fv_q3a_xq_{k};",
                    f"  always_ff @({src} or {ev}) if ({cond}) fv_q3a_xq_{k} <= 1'b1; "
                    f"else if {fire} fv_q3a_xq_{k} <= 1'b0;"]
            cancels.append(f"fv_q3a_xq_{k}")
        start = "(fv_q3a_xd_src != fv_q3a_xd_dst)" + "".join(f" && !{c}" for c in cancels)
        start = f"({start})"
        window_seq = f"##[{xdom['lo']}:{xdom['hi']}] ({xdom['response']})"
        items[label] = _item_text(label, "assert", dst, disable,
                                  f"($past(1'b1) && {start}) |-> {window_seq}")
        items["fv_q3a_act"] = _item_text("fv_q3a_act", "cover", src, None, rooted(ante, src))
        items["fv_q3a_act_free"] = _item_text("fv_q3a_act_free", "cover", src, disable, ante)
        if resets:
            items["fv_q3a_rooted"] = _item_text(
                "fv_q3a_rooted", "assert", dst, None,
                f"({rooted(PAST1 + ' && ' + start, dst)}) |-> {window_seq}")
        check_clock = dst
    elif role == "assert":
        if ante is not None:
            guard = f"$past(1'b1) ##0 ({ante})" if is_sequence(ante) else f"$past(1'b1) && ({ante})"
            gated = f"({guard}) {op} {cons}"
        else:
            gated = f"$past(1'b1) |-> ({body})"
        items[label] = _item_text(label, "assert", clock, disable, gated)
        act = ante if ante is not None else ONE
        items["fv_q3a_act"] = _item_text("fv_q3a_act", "cover", clock, None, rooted(act, clock))
        items["fv_q3a_act_free"] = _item_text("fv_q3a_act_free", "cover", clock, disable, act)
        if resets:
            if ante is not None:
                items["fv_q3a_rooted"] = _item_text("fv_q3a_rooted", "assert", clock, None,
                                                    f"({rooted(ante, clock)}) {op} {cons}")
            else:
                items["fv_q3a_rooted"] = _item_text("fv_q3a_rooted", "assert", clock, None,
                                                    f"({rooted(ONE, clock)}) |-> ({body})")
    elif role == "cover":
        items[label] = _item_text(label, "cover", clock, None, rooted(body, clock))
        items["fv_q3a_cov_free"] = _item_text("fv_q3a_cov_free", "cover", clock, disable, body)
    else:  # assume: the target is part of the environment; probe its activation
        act = ante if ante is not None else ONE
        items["fv_q3a_act"] = _item_text("fv_q3a_act", "cover", clock, None, rooted(act, clock))
        items["fv_q3a_act_free"] = _item_text("fv_q3a_act_free", "cover", clock, disable, act)
    items["fv_q3a_env_rst"] = _item_text("fv_q3a_env_rst", "cover", check_clock, None,
                                         rooted(ONE, check_clock))
    items["fv_q3a_env"] = _item_text("fv_q3a_env", "cover", check_clock, None, "1'b1")
    # Toggle flops for the per-domain reset prefix (declared only where used).
    edges = clock_edges(design.get("clocks"))
    toggles = {r["clock"]: f"  logic {toggle_name(r['clock'])};\n"
                           f"  always_ff @({r.get('edge') or edges.get(r['clock'], 'posedge')} {r['clock']}) "
                           f"{toggle_name(r['clock'])} <= !{toggle_name(r['clock'])};"
               for r in resets if r.get("clock")}
    return {"clock": clock, "disable": disable, "body": body, "antecedent": ante, "op": op,
            "items": items, "helpers": helpers, "aux": aux + aux_pulse, "toggles": toggles,
            "extra_ports": extra_ports, "cross_domain": xdom, "check_clock": check_clock}


def checker_text(parsed: dict[str, Any], assumptions: list[str], helpers: dict[str, str],
                 items: dict[str, str], pid: str, aux: list[str] | None = None,
                 toggles: dict[str, str] | None = None, extra_ports: list[str] | None = None) -> str:
    header = parsed["header"]
    for name in extra_ports or []:
        header += f",\n  input logic {name}"
    lines = [f"// Generated by formal-sva/fv_q3aformal.py for {pid}: one check plus the environment.",
             f"module {CHECKER_MODULE} (", "  " + header, ");"]
    body = "\n".join(list(assumptions) + list((helpers or {}).values()) + list(items.values()))
    decls = parsed.get("check_decls")
    if decls is None:
        decls = slice_statements(parsed.get("stmts") or [], body + "\n" + "\n".join(aux or []))
        decls, dropped = drop_initials(decls, parsed.get("reset_signals") or [])
        parsed.setdefault("dropped_initials", set()).update(dropped)
    if decls:
        lines.append("  // checker declarations and spec models used by this check")
        lines.extend("  " + d for d in decls)
    used_toggles = [txt for clk, txt in (toggles or {}).items() if toggle_name(clk) in body]
    if aux or used_toggles:
        lines.append("  // auxiliary per-clock logic (initial values unconstrained; only changes are used)")
        lines.extend(aux or [])
        lines.extend(used_toggles)
    lines.append("  // environment assumptions")
    lines.extend(assumptions)
    if helpers:
        lines.append("  // reset model")
        lines.extend(helpers.values())
    lines.append("  // check")
    lines.extend(items.values())
    lines.append("endmodule")
    return "\n".join(lines) + "\n"


# -- trace conversion ------------------------------------------------------------------------------

def _is_one(value: Any) -> bool:
    try:
        return int(str(value), 16) == 1
    except (TypeError, ValueError):
        return False


def _hex_to_bits(value: str, width: int) -> str:
    v = str(value).strip().lower()
    try:
        n = int(v, 16) if v.startswith("0x") else int(v, 2) if v.startswith("0b") else int(v)
        return format(n, "b").zfill(width)[-width:]
    except ValueError:
        return "x" * width


def write_vcd(path: Path, window: dict[str, Any], clocks: list[str]) -> list[str]:
    """Write a VCD from a Q3A-TRACE-WINDOW-1 document; returns the dumped names."""
    frames = int(window.get("frame_count") or 0)
    sigs = window.get("signals") or []
    events = {s["name"][len("__q3a_event_"):]: s for s in sigs
              if str(s.get("name", "")).startswith("__q3a_event_")}
    keep = [s for s in sigs if "__q3a" not in str(s.get("name", ""))
            and not str(s.get("name", "")).startswith(CHK_INST + ".")]

    def series(sig: dict[str, Any]) -> list[str]:
        width = int(sig.get("width") or 1)
        vals: list[str] = []
        changes = sorted(((int(f), v) for f, v in sig.get("changes") or []), key=lambda x: x[0])
        cur = "x" * width
        ci = 0
        for t in range(frames):
            while ci < len(changes) and changes[ci][0] <= t:
                cur = _hex_to_bits(changes[ci][1], width)
                ci += 1
            vals.append(cur)
        return vals

    data = [(str(s["name"]), int(s.get("width") or 1), series(s)) for s in keep
            if str(s["name"]) not in clocks]
    clock_series: list[tuple[str, list[str]]] = []
    for c in clocks:
        ev = events.get(c)
        ticks = series(ev) if ev else ["1"] * frames
        clock_series.append((c, ticks))
    ids: dict[str, str] = {}

    def vid(i: int) -> str:
        chars = "!#$%&'()*+,-./:;<=>?@ACDEFGHIJKLMNOPQRSTUVWYZ^_`acdefghijklmnopqrstuvwyz"
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, len(chars))
            s = chars[r] + s
        return s

    lines = ["$version formal-sva q3aformal trace window conversion $end", "$timescale 1ns $end"]
    tree: dict[str, Any] = {}
    allnames = [(c, 1) for c, _ in clock_series] + [(n, w) for n, w, _ in data]
    for idx, (name, width) in enumerate(allnames):
        ids[name] = vid(idx)
        parts = name.split(".")
        node = tree
        for scope in parts[:-1]:
            node = node.setdefault(scope, {})
        node.setdefault("__vars__", []).append((parts[-1], width, ids[name]))

    def emit(node: dict[str, Any], scope: str) -> None:
        lines.append(f"$scope module {scope} $end")
        for leaf, width, ident in node.get("__vars__", []):
            lines.append(f"$var wire {width} {ident} {leaf} $end")
        for k, child in node.items():
            if k != "__vars__":
                emit(child, k)
        lines.append("$upscope $end")

    emit(tree, TOP_MODULE)
    lines.append("$enddefinitions $end")

    def fmt(width: int, bits: str, ident: str) -> str:
        return f"{bits}{ident}" if width == 1 else f"b{bits} {ident}"

    # Frame t's values are set at #2t with the clocks low, and a clock that ticks in
    # frame t rises at #2t+1: like a simulator dump, the value sampled at an edge is
    # the one just before it, so the last frame (the failing or covering sample) has
    # its own edge and shows in cycle tables.
    last: dict[str, str] = {}
    for t in range(frames):
        lines.append(f"#{2 * t}")
        for c, _ticks in clock_series:
            lines.append(fmt(1, "0", ids[c]))
        for name, width, vals in data:
            if last.get(name) != vals[t]:
                lines.append(fmt(width, vals[t], ids[name]))
                last[name] = vals[t]
        lines.append(f"#{2 * t + 1}")
        for c, ticks in clock_series:
            lines.append(fmt(1, "1" if ticks[t] == "1" else "0", ids[c]))
    lines.append(f"#{2 * frames}")
    for c, _ticks in clock_series:
        lines.append(fmt(1, "0", ids[c]))
    write_text(path, "\n".join(lines) + "\n")
    return [n for n, _w in allnames]


# -- the runner --------------------------------------------------------------------------------------

class _Run:
    def __init__(self, harness: dict[str, Any], prop: dict[str, Any], cfg: dict[str, Any],
                 depth: int | None, timeout_s: int | None, induction: bool | None, quiet: bool):
        self.harness = harness
        self.prop = prop
        self.cfg = cfg
        self.quiet = quiet
        self.root = Path(harness["_root"])
        paths = harness.get("_paths") or {}
        self.design = harness.get("design") or {}
        formal = harness.get("formal") or {}
        self.pid = str(prop.get("id"))
        self.file_san = str(prop.get("file_san") or sanitize(self.pid).lower())
        self.mode = str(prop.get("mode") or prop.get("role") or "assert")
        if self.mode not in ("assert", "cover", "assume"):
            self.mode = "assert"
        self.depth = max(1, int(depth or prop.get("depth") or formal.get("depth") or 12))
        self.timeout_s = max(1, int(timeout_s or formal.get("timeout_s") or cfg.get("timeout_s") or 300))
        self.started = time.monotonic()
        self.deadline = self.started + self.timeout_s
        want = formal.get("induction", True) if induction is None else induction
        self.engine = str(cfg.get("engine") or "pdr").lower()
        if self.engine not in ("pdr", "bmc", "induction"):
            self.engine = "pdr"
        if induction is False and self.engine == "induction":
            self.engine = "pdr"
        self.want_induction = bool(want)
        build = Path(paths.get("build") or (self.root / "formal" / "build"))
        self.build_root = build / "q3aformal" / self.file_san
        self.logs_dir = Path(paths.get("reports") or (self.root / "formal" / "reports")) / "logs"
        self.phases: list[dict[str, Any]] = []
        self.notes: list[str] = []
        self.staged: dict[str, str] = {}
        self.line_maps: dict[str, list[dict[str, Any]]] = {}   # generated context file -> line map
        self.n_phase = 0

    # -- helpers
    def remaining(self) -> float:
        return self.deadline - time.monotonic()

    def log(self, msg: str) -> None:
        if not self.quiet:
            eprint(f"[{self.pid}] {msg}")

    def map_paths(self, text: str) -> str:
        for staged, orig in self.staged.items():
            text = text.replace(staged, orig)
        if self.line_maps:
            from fv_context import map_lines
            for path, lmap in self.line_maps.items():
                text = map_lines(text, path, lmap)
        return text

    def diagnostics(self, obj: dict[str, Any], stderr: str) -> list[str]:
        out: list[str] = []
        for d in obj.get("diagnostics") or []:
            if isinstance(d, dict) and d.get("message"):
                out.append(f"{d.get('code') or 'Q3A'}: {self.map_paths(str(d['message']))}")
        for line in (stderr or "").splitlines():
            s = line.strip()
            if re.match(r"^Q3A_\w*(ERROR|UNSUPPORTED)\b", s):
                s = self.map_paths(s)
                if not any(s.split(" ", 1)[-1] in o for o in out):
                    out.append(s)
        return out

    def setup(self) -> None:
        q3a_dir = self.build_root.parent
        if self.build_root.exists() and self.build_root.name == self.file_san and q3a_dir.name == "q3aformal":
            shutil.rmtree(self.build_root)
        (self.build_root / "runs").mkdir(parents=True, exist_ok=True)
        (self.build_root / "work").mkdir(parents=True, exist_ok=True)
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        for old in self.logs_dir.glob(f"{self.file_san}.*.q3a.log"):
            old.unlink()

    def stage(self) -> tuple[Path, str, str, list[str], list[str], list[str]]:
        """Stage sources; return (project dir, DUT text, checker text, sources, includes, defines)."""
        files = self.harness.get("files") or {}
        project = self.build_root / "project"
        src = project / "src"
        src.mkdir(parents=True, exist_ok=True)
        used: set[str] = set()
        rel_sources: list[str] = []
        dut_text = []

        def place(path: Path, sub: Path) -> str:
            name = re.sub(r"[^A-Za-z0-9_.-]", "_", path.name)
            stem, suf = Path(name).stem, Path(name).suffix
            i = 2
            while name in used:
                name = f"{stem}_{i}{suf}"
                i += 1
            used.add(name)
            shutil.copy2(path, sub / name)
            rel = f"src/{name}"
            self.staged[rel] = rel_to(self.root, path)
            cjson = path.parent / "context.json"
            if path.name.startswith("fv_ctx_") and cjson.is_file():
                # A target checked inside its parent: map lines of the generated copy of
                # the parent back to the user's source in every diagnostic.
                try:
                    lmap = json.loads(cjson.read_text(encoding="utf-8")).get("line_map") or []
                except (OSError, ValueError):
                    lmap = []
                if lmap:
                    self.line_maps[self.staged[rel]] = lmap
            return rel

        dut_paths: list[Path] = []
        for raw in files.get("dut") or []:
            p = Path(raw)
            p = p if p.is_absolute() else self.root / p
            if not p.is_file():
                raise Q3AConstructError(f"DUT source not found: {p}")
            dut_paths.append(p)
        kept, pruned = prune_sources(dut_paths, str((self.harness.get("design") or {}).get("top") or ""))
        self.source_selection = {"kept": [rel_to(self.root, p) for p in kept],
                                 "pruned": [rel_to(self.root, p) for p in pruned]}
        for p in kept:
            rel_sources.append(place(p, src))
            dut_text.append(p.read_text(encoding="utf-8", errors="replace"))
            for hdr in p.parent.iterdir():
                if hdr.suffix in (".vh", ".svh", ".h", ".inc") and hdr.name not in used:
                    shutil.copy2(hdr, src / hdr.name)
                    used.add(hdr.name)
        include_lines = []
        for i, raw in enumerate(files.get("include_dirs") or []):
            d = Path(raw)
            d = d if d.is_absolute() else self.root / d
            if d.is_dir():
                dst = project / "inc" / f"d{i}"
                shutil.copytree(d, dst)
                include_lines.append(f'include_dir "inc/d{i}"')
        define_lines = []
        for item in files.get("defines") or []:
            name, _, value = str(item).partition("=")
            name = name.strip()
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", name):
                define_lines.append(f"define {name} {value.strip()}".rstrip())
        chk = files.get("sva_checker")
        if not chk:
            raise Q3AConstructError("harness missing files.sva_checker for q3aformal backend")
        cp = Path(chk)
        cp = cp if cp.is_absolute() else self.root / cp
        if not cp.is_file():
            raise Q3AConstructError(f"SVA checker not found: {cp}")
        self.checker_src = cp
        return project, "\n".join(dut_text), cp.read_text(encoding="utf-8"), rel_sources, \
            include_lines, define_lines

    # -- tool phases
    def phase(self, name: str, kind: str, label: str, frames: int | None = None,
              budget_s: float | None = None) -> dict[str, Any]:
        """kind: proof | bounded | induction | verify."""
        self.n_phase += 1
        tag = f"{self.n_phase:02d}_{name}"
        pdir = self.build_root / "runs" / tag
        if pdir.exists():
            shutil.rmtree(pdir)
        pdir.mkdir(parents=True)
        q3a_name = f"{CHK_INST}.{label}"
        rec: dict[str, Any] = {"phase": name, "kind": kind, "property_name": q3a_name,
                               "profile": self.profile, "engine": None, "dir": rel_to(self.root, pdir)}
        remaining = self.remaining() if budget_s is None else min(self.remaining(), budget_s)
        if remaining < 1.0:
            rec.update({"status": "TIMEOUT", "error": "adapter time budget exhausted before this phase",
                        "timed_out": True, "returncode": None, "elapsed_s": 0.0, "argv": [],
                        "json": {}, "diagnostics": []})
            self.phases.append(rec)
            return rec
        ms = str(max(1, min(TIMEOUT_MS_LIMIT, int(remaining * 1000))))
        if label not in self.manifests:
            raise FvError(f"internal: no manifest for check {label}")
        exe, man = self.exe, str(self.manifests[label])
        rec["manifest"] = man
        ev = pdir / "evidence"
        bundle = pdir / "bundle"
        family = PROVE_FAMILY[self.profile]
        mq = self.cfg.get("max_queries")
        if family == "prove":
            if kind == "proof":
                rec["engine"] = "pdr"
                argv = [exe, "prove", man, "--timeout-ms", ms, "--engine", "pdr", "--property", q3a_name,
                        "--evidence-dir", ev, "--max-depth", self.pdr_depth]
                if mq:
                    argv += ["--max-queries", int(mq)]
                argv += ["--bundle-dir", bundle, "--trace-all"]
            elif kind == "bounded":
                rec["engine"] = "bmc"
                argv = [exe, "prove", man, "--timeout-ms", ms, "--engine", "bmc", "--property", q3a_name,
                        "--frames", frames or self.frames_for(label), "--bundle-dir", bundle, "--trace-all"]
            elif kind == "induction":
                rec["engine"] = "induction"
                argv = [exe, "prove", man, "--timeout-ms", ms, "--engine", "induction", "--property",
                        q3a_name, "--k", self.induction_k, "--output-prefix", pdir / "induction",
                        "--bundle-dir", bundle, "--trace-all"]
            else:
                raise FvError(f"internal: unknown phase kind {kind}")
        else:
            if kind == "proof":
                rec["engine"] = "pdr-events"
                argv = [exe, "dev-prove-events", man, "--property", q3a_name, "--output-dir", ev,
                        "--max-depth", self.pdr_depth, "--timeout-ms", ms, "--memory-mib", self.memory_mib]
                if mq:
                    argv += ["--max-queries", int(mq)]
            elif kind == "bounded":
                rec["engine"] = "bmc-events"
                argv = [exe, "dev-check-events", man, "--property", q3a_name, "--output-dir", ev,
                        "--frames", frames or self.frames_for(label), "--timeout-ms", ms,
                        "--memory-mib", self.memory_mib]
            else:
                raise FvError(f"internal: phase kind {kind} is not available for {self.profile}")
        self.log(f"q3aformal {name} ({rec['engine']}, {self.profile})")
        res = _exec(argv, self.build_root / "work", remaining + 20,
                    memory_limit_mib=hard_memory_mib(int(getattr(self, "memory_mib", 0)
                                                         or default_memory_mib(self.cfg))))
        status, obj, err = classify(res)
        rec.update({
            "argv": res["argv"], "returncode": res.get("returncode"), "timed_out": res.get("timed_out"),
            "elapsed_s": res.get("elapsed_s"), "status": status, "json": obj, "error": err,
            "diagnostics": self.diagnostics(obj, res.get("stderr") or ""),
        })
        if status in INPUT_REJECTED or status == "ENGINE_ERROR":
            rec["error"] = rec["error"] or "; ".join(rec["diagnostics"][:3]) or f"q3aformal reported {status}"
        log = self.logs_dir / f"{self.file_san}.{tag}.q3a.log"
        write_text(log, "$ " + " ".join(res["argv"]) + f"\n# exit {res.get('returncode')}"
                   + (" (timed out)" if res.get("timed_out") else "")
                   + "\n# --- stdout\n" + (res.get("stdout") or "")
                   + "\n# --- stderr\n" + (res.get("stderr") or ""))
        rec["log"] = rel_to(self.root, log)
        trace = None
        if family == "prove":
            cand = bundle / "properties" / q3a_name / "trace.q3atrace"
            trace = cand if cand.is_file() else None
        else:
            cand = ev / "witness.q3t"
            trace = cand if cand.is_file() else None
        rec["trace_file"] = str(trace) if trace else None
        rec["evidence_dir"] = str(ev) if ev.exists() else None
        self.phases.append(rec)
        return rec

    def frames_for(self, label: str) -> int:
        if label == "fv_q3a_rooted":
            want = self.n_cycles + self.depth
        elif label in ("fv_q3a_act", "fv_q3a_env_rst") or \
                (self.mode == "cover" and label == self.target_label):
            want = self.n_cycles + self.window + 2
        else:
            want = self.depth
        # Event-mask BMC explores free clock schedules; its cost grows quickly.
        cap = int(self.cfg.get("event_bmc_frames") or 16) if self.profile == PROFILE_EVENT else BMC_FRAMES_LIMIT
        frames = max(1, min(BMC_FRAMES_LIMIT, want, max(cap, self.n_cycles + 2)))
        if frames < want:
            note = (f"event-mask bounded checks limited to {frames} global steps "
                    "(tools.json event_bmc_frames)")
            if note not in self.notes:
                self.notes.append(note)
        return frames

    def verify(self, rec: dict[str, Any]) -> dict[str, Any]:
        ev = rec.get("evidence_dir")
        out: dict[str, Any] = {"status": "NOT_RUN"}
        if not ev:
            out["error"] = "no evidence directory"
            return out
        if PROVE_FAMILY[self.profile] == "prove":
            argv = [self.exe, "verify-pdr", rec["manifest"], "--property", rec["property_name"],
                    "--evidence-dir", ev]
        else:
            argv = [self.exe, "dev-verify-event-proof", rec["manifest"], "--property",
                    rec["property_name"], "--evidence-dir", ev]
        res = _exec(argv, self.build_root / "work", max(30.0, self.remaining() + 20),
                    memory_limit_mib=hard_memory_mib(int(getattr(self, "memory_mib", 0)
                                                         or default_memory_mib(self.cfg))))
        self.n_phase += 1
        log = self.logs_dir / f"{self.file_san}.{self.n_phase:02d}_verify_proof.q3a.log"
        write_text(log, "$ " + " ".join(res["argv"]) + f"\n# exit {res.get('returncode')}\n# --- stdout\n"
                   + (res.get("stdout") or "") + "\n# --- stderr\n" + (res.get("stderr") or ""))
        out.update({"argv": res["argv"], "returncode": res.get("returncode"), "log": rel_to(self.root, log),
                    "command": argv[1]})
        text = (res.get("stdout") or "") + "\n" + (res.get("stderr") or "")
        if PROVE_FAMILY[self.profile] == "prove":
            ok = res.get("returncode") == 0 and "Q3A_PDR_CERTIFICATE VERIFIED" in text \
                and "REJECTED" not in text
            out["status"] = "VERIFIED" if ok else "REJECTED"
            out["lines"] = [l.strip() for l in text.splitlines() if l.strip().startswith("Q3A_PDR_")][:6]
        else:
            status, obj, err = classify(res)
            out["status"] = "VERIFIED" if status == "PROOF_REVALIDATED" else "REJECTED"
            out["tool_status"] = status
            if err:
                out["error"] = err
        return out

    def convert_trace(self, rec: dict[str, Any], dest: Path) -> dict[str, Any] | None:
        trace = rec.get("trace_file")
        if not trace:
            return None
        cwd = self.build_root / "work"
        r0 = _exec([self.exe, "trace", "window", trace, "--first", "0", "--last", "0"], cwd, 60)
        try:
            head = json.loads((r0.get("stdout") or "").strip())
            frames = int(head["frame_count"])
        except Exception:
            self.notes.append(f"trace window failed for {trace}: {(r0.get('stderr') or '').strip()[:200]}")
            return None
        r1 = _exec([self.exe, "trace", "window", trace, "--first", "0", "--last", str(max(0, frames - 1))],
                   cwd, 120)
        try:
            window = json.loads((r1.get("stdout") or "").strip())
        except Exception:
            self.notes.append(f"trace window failed for {trace}: {(r1.get('stderr') or '').strip()[:200]}")
            return None
        clocks = [c for c in _clock_signals(self.design)
                  if c in {p["name"] for p in _ports(self.harness)}]
        names = write_vcd(dest, window, clocks)
        values: dict[str, list[str]] = {}
        events: dict[str, list[str]] = {}
        for s in window.get("signals") or []:
            is_event = s["name"].startswith("__q3a_event_")
            if ("__q3a" in s["name"] and not is_event) or s["name"].startswith(CHK_INST + "."):
                continue
            seq, cur, ci = [], None, 0
            ch = sorted(((int(f), v) for f, v in s.get("changes") or []), key=lambda x: x[0])
            for t in range(frames):
                while ci < len(ch) and ch[ci][0] <= t:
                    cur = ch[ci][1]
                    ci += 1
                seq.append(cur)
            if is_event:
                events[s["name"][len("__q3a_event_"):]] = seq
            else:
                values[s["name"]] = seq
        return {"vcd": dest, "frames": frames, "candidate": window.get("candidate_frame"),
                "signals": names, "values": values, "events": events, "trace_file": trace}

    def reset_rooted(self, tr: dict[str, Any]) -> bool | None:
        if not self.resets:
            return None
        # Every domain: its first `cycles` clock edges in the trace see its reset active.
        for r in self.resets:
            seq = tr["values"].get(r["signal"])
            if not seq:
                return False
            ev = tr.get("events", {}).get(r["clock"])
            ticks = [t for t in range(tr["frames"]) if ev is None or _is_one(ev[t])]
            if len(ticks) < r["cycles"]:
                return False
            want = 1 if r["active"] == "high" else 0
            for t in ticks[:r["cycles"]]:
                try:
                    if int(str(seq[t]), 16) != want:
                        return False
                except (TypeError, ValueError):
                    return False

        def release_frame(r: dict[str, Any]) -> int | None:
            want = 1 if r["active"] == "high" else 0
            for t, v in enumerate(tr["values"].get(r["signal"]) or []):
                try:
                    if int(str(v), 16) != want:
                        return t
                except (TypeError, ValueError):
                    return t
            return None
        by_sig = {r["signal"]: r for r in self.resets}
        for r in self.resets:
            rel = release_frame(r)
            for a in r.get("release_after") or []:
                arel = release_frame(by_sig[a])
                if rel is not None and (arel is None or arel >= rel):
                    return False
        return True

    def cex_rows(self, tr: dict[str, Any], status: str, kind: str) -> list[str]:
        rows = [f"trace_vcd: {rel_to(self.root, tr['vcd'])}",
                f"q3a_trace: {rel_to(self.root, Path(tr['trace_file']))}",
                f"Q3A {kind} {status} at frame {tr.get('candidate')} of {tr['frames']} "
                f"(profile {self.profile})"]
        names = [n for n in tr["values"] if "." not in n][:12]
        for t in range(tr["frames"]):
            for n in names:
                v = tr["values"][n][t]
                if t == 0 or v != tr["values"][n][t - 1]:
                    rows.append(f"frame={t} {n}={v}")
                if len(rows) >= 160:
                    return rows
        return rows

    # -- property flows
    def summary(self, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        if not rec:
            return None
        line = f"Q3A {rec.get('phase')} [{rec.get('engine')}, {self.profile}]: {rec.get('status')}"
        if rec.get("error"):
            line += f" - {rec['error']}"
        return {"result": str(rec.get("status") or "").lower(), "status": rec.get("status"),
                "line": line[:400], "returncode": rec.get("returncode"), "timed_out": rec.get("timed_out"),
                "elapsed_s": rec.get("elapsed_s"), "log": rec.get("log"), "argv": rec.get("argv"),
                "property_name": rec.get("property_name"), "engine": rec.get("engine"),
                "phase": rec.get("phase")}

    def error_for(self, rec: dict[str, Any]) -> tuple[str, str]:
        st = rec.get("status")
        stop = (rec.get("json") or {}).get("stop_detail") or {}
        if st == "RESOURCE_LIMIT" and stop.get("stage") == "pdr_certificate":
            return "TIMEOUT", (f"{rec.get('phase')}: PDR found an inductive invariant but its DRAT certificate "
                               f"({stop.get('obligation')}) exceeds the tool's fixed proof-checker limits; "
                               "not a checked proof")
        if st in BUDGET_EXHAUSTED or rec.get("timed_out"):
            detail = f" [{stop.get('stage')}: {stop.get('reason')}]" if stop else ""
            return "TIMEOUT", f"{rec.get('phase')}: {st}{detail} (time, memory or query budget exhausted)"
        if st == "UNKNOWN":
            js = rec.get("json") or {}
            if js.get("resource_limit") or self.remaining() < 1.0:
                return "TIMEOUT", f"{rec.get('phase')}: UNKNOWN with exhausted budget"
            return "ERROR", (f"{rec.get('phase')}: q3aformal returned UNKNOWN (no verdict within PDR "
                             f"max-depth {self.pdr_depth}); raise pdr_max_depth/max_queries in tools.json")
        if st in ("UNSUPPORTED", "REJECTED"):
            return "ERROR", (f"UNSUPPORTED_CONSTRUCT: profile {self.profile} rejected the design: "
                             + ("; ".join(rec.get("diagnostics") or [])[:600] or st))
        if st in ("SETUP_ERROR", "ELABORATION_ERROR"):
            return "ERROR", f"{st}: " + ("; ".join(rec.get("diagnostics") or [])[:600] or rec.get("error") or st)
        return "ERROR", rec.get("error") or f"q3aformal {rec.get('phase')} reported {st}"

    def bounded_first_budget(self) -> float:
        """Seconds for the bounded witness search that runs before PDR (0: off).

        tools.json ``cover_bounded_first_s`` (default 30) caps it; it never takes more than
        15 % of what is left, so a bounded check that stalls (event-mask capacity, P3)
        leaves PDR most of the budget."""
        try:
            cap = float(self.cfg.get("cover_bounded_first_s", 30))
        except (TypeError, ValueError):
            cap = 30.0
        if cap <= 0:
            return 0.0
        return max(5.0, min(cap, 0.15 * self.remaining()))

    def reach(self, label: str, name: str, bounded_ok: bool = True) -> dict[str, Any]:
        """Cover search; returns phase record with normalised 'reach' key."""
        if self.engine == "bmc":
            rec = self.phase(name, "bounded", label)
        else:
            rec = pre = None
            first = self.bounded_first_budget() if bounded_ok else 0.0
            if first > 0:
                # Witnesses are usually shallow: a bounded search finds them in seconds where
                # PDR can spend the whole budget (riscv_v2 core, PRP-F07-03: COVERED by a
                # 16-step bounded check in 2 s, TIMEOUT after 300 s of PDR). Search on a
                # slice of the budget first; PDR keeps the rest (deeper witness or proof of
                # unreachability).
                pre = self.phase(name + "_bounded_first", "bounded", label, budget_s=first)
                if pre["status"] == "COVERED":
                    rec = pre
            if rec is None:
                rec = self.phase(name, "proof", label)
                if rec["status"] in INCONCLUSIVE and pre is not None and pre["status"] in BOUNDED_NO_WITNESS:
                    rec = pre       # an inconclusive PDR: the clean bound is the best answer
                elif first <= 0 and rec["status"] in INCONCLUSIVE and bounded_ok and self.remaining() > 1:
                    rec2 = self.phase(name + "_bounded", "bounded", label)
                    if rec2["status"] in {"COVERED"} | BOUNDED_NO_WITNESS:
                        rec = rec2
        st = rec["status"]
        if st == "COVERED":
            rec["reach"] = "COVERED"
        elif st == "UNREACHABLE":
            rec["reach"] = "UNREACHABLE"
        elif st in BOUNDED_NO_WITNESS:
            rec["reach"] = "NOT_REACHED_WITHIN_BOUND"
        elif st in INCONSISTENT:
            rec["reach"] = "INCONSISTENT"
        else:
            rec["reach"] = "INCONCLUSIVE"
        return rec

    def vacuity_for_pass(self, result: dict[str, Any]) -> None:
        """Activation must be shown from reset for a passing assertion."""
        act = self.reach("fv_q3a_act", "activation_cover")
        detail: dict[str, Any] = {"condition": self.helpers.get("antecedent") or "1'b1",
                                  "reset_rooted_window": self.window,
                                  "activation_cover": act["status"], "log": act.get("log")}
        if act["reach"] == "COVERED":
            result["vacuity"] = "NOT_DETECTED"
            detail["status"] = "NOT_DETECTED"
            # Keep the witness as a Q3A trace only: a VCD next to a passing result
            # would be picked up as the property's own trace by the waveform step.
            if act.get("trace_file"):
                detail["witness_trace"] = rel_to(self.root, Path(act["trace_file"]))
            result["vacuity_detail"] = detail
            return
        if act["reach"] == "INCONCLUSIVE":
            # Keep the verdict: the run-level ACT-* cover of the same trigger decides
            # activation (fv_coverage.apply_activation). If that cover is not reached
            # either, the assertion is "activation UNCHECKED", which blocks signoff.
            # Turning a clean pass into TIMEOUT here hid 41 passing assertions on the
            # validation IPs although their ACT-* covers were COVERED.
            _status, why = self.error_for(act)
            result["vacuity"] = "INCOMPLETE"
            detail["status"] = "INCOMPLETE"
            detail["reason"] = f"in-assertion activation search inconclusive ({why}); see the ACT-* cover"
            result["vacuity_detail"] = detail
            return
        free = self.reach("fv_q3a_act_free", "activation_cover_unrestricted", bounded_ok=False)
        env = self.reach("fv_q3a_env_rst", "env_cover", bounded_ok=False) \
            if act["reach"] != "INCONSISTENT" else act
        detail["activation_cover_unrestricted"] = free["status"]
        detail["env_cover"] = env["status"]
        if act["reach"] == "INCONSISTENT" or env["reach"] in ("UNREACHABLE", "INCONSISTENT",
                                                               "NOT_REACHED_WITHIN_BOUND"):
            reason = "assumptions inconsistent (no legal trace after reset)"
        elif free["reach"] in ("UNREACHABLE", "INCONSISTENT"):
            reason = "antecedent is unreachable under the assumptions (complete)"
        else:
            reason = (f"antecedent not reached within {self.n_cycles}+{self.window} cycles after reset "
                      "(reachable only from non-reset states or deeper than the window)")
        result["vacuity"] = "DETECTED"
        detail["status"] = "DETECTED"
        detail["reason"] = reason
        result["vacuity_detail"] = detail
        result["pre_vacuity_status"] = result["status"]
        result["status"] = "VACUOUS_PASS"
        result["error"] = f"vacuous pass: {reason}"

    def activation_within_bound(self, result: dict[str, Any], bound: int) -> None:
        """A bounded pass means something only if the trigger occurs inside the bound.

        The activation witness is searched with its own (deeper) window, so a BMC_PASS
        whose reached bound was cut short by the time budget can sit next to
        "activation WITNESSED" although the check never saw a single trigger.
        Re-check the activation cover with exactly the reached bound.
        """
        result["effective_depth"] = int(bound)
        # Event-mask frames are global steps over every clock: the reset prefix lasts
        # about n_cycles edges of each clock.  A bound inside it checks reset values only.
        n_clk = max(1, len(_clock_signals(self.design)))
        prefix = int(self.n_cycles) * n_clk
        if result.get("status") == "BMC_PASS" and int(bound) <= prefix + 1:
            result["pre_vacuity_status"] = "BMC_PASS"
            result["status"] = "TIMEOUT"
            result["error"] = (f"bounded check reached only {bound} global steps, inside the reset prefix "
                               f"(~{prefix} steps for {n_clk} clock(s)); nothing after reset was checked. "
                               "Raise timeout_s, narrow the configuration, or use another backend")
            return
        if result.get("status") != "BMC_PASS" or "fv_q3a_act" not in self.helpers["items"] \
                or not self.helpers.get("antecedent") or self.remaining() <= 1:
            return
        # The trigger must leave room for a whole attempt inside the bound: a trigger in
        # the last `window` cycles arms an attempt the bound cuts off (weak assertion).
        window_steps = int(self.prop.get("window") or 0) * n_clk
        frames = int(bound) - window_steps
        if frames <= prefix + 1:
            # No step after the reset prefix leaves room for a whole attempt.
            rec = {"status": "BOUNDED_COVER_MISS"}
        else:
            rec = self.phase("activation_within_bound", "bounded", "fv_q3a_act", frames=frames,
                             budget_s=max(5.0, min(60.0, self.remaining() / 2)))
        detail = result.setdefault("vacuity_detail", {})
        detail["activation_within_bound"] = rec["status"]
        if rec["status"] in BOUNDED_NO_WITNESS:
            result["pre_vacuity_status"] = "BMC_PASS"
            result["status"] = "VACUOUS_PASS"
            result["vacuity"] = "DETECTED"
            detail["status"] = "DETECTED"
            detail["reason"] = (f"the bounded check reached {bound} steps, but the trigger is first "
                                f"reachable later; no checked step activated the assertion"
                                if not window_steps else
                                f"the bounded check reached {bound} steps, but no trigger occurs at "
                                f"least {self.prop.get('window')} cycle(s) before the bound, so no "
                                "attempt was checked to its end")
            result["error"] = ("vacuous within the bound: " + detail["reason"]
                               + "; raise the depth or the time budget")

    def deepen(self, name: str, label: str, top: int, reserve: float,
               first: int | None = None) -> tuple[dict[str, Any] | None, int]:
        """Bounded checks of growing depth; returns (decisive or last record, deepest clean bound).

        Stops at the first violation; event-mask BMC cost can jump by orders of
        magnitude between depths, so each deeper step first gets at most ~25x the
        previous step's time. When that capped attempt runs out of time, the same
        depth is retried once with the rest of the budget (minus ``reserve``)
        instead of returning with most of the budget unused. Event-mask BMC time is
        not monotonic in depth either (a shallow bound can take longer than a deeper
        one), and a clean deeper bound covers every shallower one, so an inconclusive
        step moves on to the next depth instead of ending the ladder.
        """
        base = max(1, first or self.n_cycles)
        steps = sorted({min(top, base + d) for d in (1, 2, 4, 8)} | {top})
        rec, reached, prev = None, 0, None
        for k, fr in enumerate(steps):
            if self.remaining() - reserve <= 1:
                break
            share = (self.remaining() - reserve) / (len(steps) - k)
            capped = False
            if prev is not None and prev.get("elapsed_s") and prev["status"] in ASSERT_NO_VIOLATION:
                cap = max(20.0, 25.0 * float(prev["elapsed_s"]))
                capped = cap < share
                share = min(share, cap)
            cur = self.phase(f"{name}_{fr}", "bounded", label, frames=fr, budget_s=max(5.0, share))
            if capped and cur["status"] not in FAILED and cur["status"] not in ASSERT_NO_VIOLATION \
                    and self.remaining() - reserve > 2.0 * max(5.0, share):
                cur = self.phase(f"{name}_{fr}_full", "bounded", label, frames=fr,
                                 budget_s=self.remaining() - reserve)
            prev = cur
            if cur["status"] in FAILED:
                return cur, reached
            if cur["status"] in ASSERT_NO_VIOLATION:
                rec, reached = cur, fr
                continue
            if rec is None:
                rec = cur
            if cur["status"] not in INCONCLUSIVE:
                break
        return rec, reached

    def run_assert(self, result: dict[str, Any]) -> None:
        label = self.target_label
        if self.engine == "bmc":
            main = self.phase("bounded_check", "bounded", label)
        elif self.engine == "induction" and PROVE_FAMILY[self.profile] == "prove":
            main = self.phase("induction_proof", "induction", label)
            result["induction"] = self.summary(main)
        else:
            if self.engine == "induction":
                self.notes.append(f"induction is not available for {self.profile}; used PDR")
            # Leave part of the budget for a bounded fallback when PDR is inconclusive.
            frac = float(self.cfg.get("pdr_budget_fraction") or 0.5) if self.cfg.get("bounded_fallback", True) else 1.0
            main = self.phase("pdr_proof", "proof", label, budget_s=max(5.0, self.timeout_s * frac))
        result["bmc"] = self.summary(main)
        st = main["status"]
        if main["kind"] == "bounded" and st in ASSERT_NO_VIOLATION:
            st = "BOUNDED_PASS"
        if st in INCONCLUSIVE and self.engine != "bmc" and self.cfg.get("bounded_fallback", True) \
                and self.remaining() > 1:
            why = self.error_for(main)[1]
            reserve = min(max(30.0, 0.2 * self.timeout_s), self.remaining() / 3)
            fb, reached = self.deepen("bounded_check", label, self.frames_for(label), reserve, first=1)
            if fb is not None:
                result["bounded_fallback"] = self.summary(fb)
                if fb["status"] in FAILED or reached:
                    self.notes.append(f"{main['phase']} inconclusive ({why}); used bounded checks "
                                      f"(deepest clean bound {reached} steps)")
                    self.bounded_reached = reached
                    main, st = fb, ("BOUNDED_PASS" if fb["status"] in ASSERT_NO_VIOLATION else fb["status"])
        if st == "PROVEN":
            if main["kind"] == "proof":
                ver = self.verify(main)
                result["proof_verification"] = ver
                if ver.get("status") != "VERIFIED":
                    result["status"] = "ERROR"
                    result["error"] = "proof certificate re-verification failed: " + \
                        "; ".join(ver.get("lines") or [ver.get("error") or ver.get("tool_status") or ""])
                    return
            else:
                result["proof_verification"] = {"status": "NOT_AVAILABLE",
                                                "note": "k-induction DRAT artifacts are checked by the tool"}
            result["status"] = "PROVEN"
            self.vacuity_for_pass(result)
            return
        if st in BOUNDED_NO_VIOLATION:
            result["status"] = "BMC_PASS"
            bound = getattr(self, "bounded_reached", 0) or self.frames_for(label)
            self.notes.append(f"bounded check found no violation in {bound} steps (not a proof)")
            reason = "; ".join(self.notes[-2:]) if getattr(self, "bounded_reached", 0) else self.notes[-1]
            result["error"] = reason
            self.vacuity_for_pass(result)
            if result["status"] == "BMC_PASS":
                result["error"] = reason
                self.activation_within_bound(result, bound)
            return
        if st in FAILED:
            tr = self.convert_trace(main, self.build_root / "trace.vcd")
            rooted = self.reset_rooted(tr) if tr else None
            result["reset_rooted"] = rooted
            if rooted is False and "fv_q3a_rooted" in self.helpers["items"] and self.remaining() > 1:
                # Bounded first (the rooted variant is bounded in trigger time anyway),
                # deepening while it stays affordable; keep time for the vacuity check.
                reserve = min(max(30.0, 0.25 * self.timeout_s), self.remaining() / 2)
                rv, reached = self.deepen("rooted_check", "fv_q3a_rooted",
                                          self.frames_for("fv_q3a_rooted"), reserve)
                if rv is None:
                    rv = {"status": "TIMEOUT", "kind": "bounded", "phase": "rooted_check"}
                # A bound that never gets past the reset prefix checks nothing.
                if rv["status"] in ASSERT_NO_VIOLATION and reached <= self.n_cycles:
                    rv = {**rv, "status": "INCONCLUSIVE"}
                self.rooted_frames = reached
                if self.engine != "bmc" and self.remaining() - reserve > 5 and \
                        (rv["status"] in INCONCLUSIVE or rv["status"] in ASSERT_NO_VIOLATION):
                    # PDR on the rooted variant covers every trace length for triggers within the
                    # reset window; keep the bounded verdict if it runs out of budget.
                    pv = self.phase("rooted_check_pdr", "proof", "fv_q3a_rooted",
                                    budget_s=max(5.0, (self.remaining() - reserve) / 2))
                    if pv["status"] in FAILED or pv["status"] == "PROVEN" or rv["status"] in INCONCLUSIVE:
                        rv = pv
                result["rooted_check"] = self.summary(rv)
                if rv["status"] in FAILED:
                    result["unrooted_trace"] = tr["trace_file"] if tr else None
                    tr2 = self.convert_trace(rv, self.build_root / "trace.vcd")
                    if tr2:
                        tr, rooted = tr2, True
                        result["reset_rooted"] = True
                elif rv["status"] in {"PROVEN"} | ASSERT_NO_VIOLATION:
                    if tr:
                        # No VCD for a non-reset trace: it is not this result's evidence.
                        Path(tr["vcd"]).unlink()
                        result["unrooted_trace"] = rel_to(self.root, Path(tr["trace_file"]))
                    result["status"] = "BMC_PASS"
                    span = (f"{self.rooted_frames} global steps" if rv["kind"] == "bounded"
                            else f"triggers within {self.n_cycles}+{self.window} samples after reset")
                    result["error"] = ("the unbounded check failed only from a non-reset initial state; the "
                                       f"reset-rooted check found no violation ({span}); bounded evidence, "
                                       "not a proof")
                    reason = result["error"]
                    self.vacuity_for_pass(result)
                    if result["status"] == "BMC_PASS":
                        result["error"] = reason
                        if rv["kind"] == "bounded" and self.rooted_frames:
                            self.activation_within_bound(result, self.rooted_frames)
                    return
                else:
                    # The only counterexample starts outside reset and the reset-rooted
                    # re-check was inconclusive: never report FAIL for it.
                    if tr:
                        Path(tr["vcd"]).unlink()
                        result["unrooted_trace"] = rel_to(self.root, Path(tr["trace_file"]))
                    status, why = self.error_for(rv) if rv.get("status") not in ASSERT_NO_VIOLATION \
                        else ("TIMEOUT", "the reset-rooted bound did not get past the reset prefix")
                    result["status"] = status if status in ("TIMEOUT", "ERROR") else "TIMEOUT"
                    result["error"] = ("counterexample found only from a non-reset initial state; the "
                                       f"reset-rooted re-check was inconclusive ({why}); not a FAIL")
                    return
            if rooted is False:
                # No reset-rooted variant could be built (no reset declared): unresolved.
                if tr:
                    Path(tr["vcd"]).unlink()
                    result["unrooted_trace"] = rel_to(self.root, Path(tr["trace_file"]))
                no_time = self.remaining() <= 1
                result["status"] = "TIMEOUT" if no_time else "ERROR"
                result["error"] = ("counterexample does not start from the reset sequence and no "
                                   "reset-rooted re-check was possible"
                                   + (" (time budget exhausted)" if no_time else " (no reset declared)")
                                   + "; not a FAIL")
                return
            result["status"] = "FAIL"
            result["error"] = (main.get("error") or "q3aformal found a replay-validated counterexample") + \
                ("" if rooted in (True, None) else
                 "; the trace does not start with the reset sequence and may be unreachable from reset")
            if tr:
                result["trace_vcd"] = rel_to(self.root, tr["vcd"])
                result["counterexample"] = self.cex_rows(tr, main["status"], "counterexample")
            else:
                result["counterexample"] = [f"Q3A {main['status']} (no trace file produced)"]
            return
        if st in INCONSISTENT:
            result["status"] = "VACUOUS_PASS"
            result["vacuity"] = "DETECTED"
            result["vacuity_detail"] = {"status": "DETECTED", "reason": "assumptions inconsistent"}
            result["error"] = "vacuous pass: assumptions inconsistent"
            return
        result["status"], result["error"] = self.error_for(main)

    def run_cover(self, result: dict[str, Any]) -> None:
        rec = self.reach(self.target_label, "cover_search")
        result["bmc"] = self.summary(rec)
        if rec["reach"] == "COVERED":
            result["status"] = "COVERED"
            tr = self.convert_trace(rec, self.build_root / "trace.vcd")
            if tr:
                result["trace_vcd"] = rel_to(self.root, tr["vcd"])
                result["counterexample"] = self.cex_rows(tr, "COVERED", "cover witness")
                # The reset-rooted search window is wider than the target depth, so the
                # witness may be longer than a depth-bounded backend would search.
                result["witness_frames"] = int(tr.get("frames") or 0)
                if result["witness_frames"] > self.depth + self.n_cycles:
                    self.notes.append(
                        f"cover witness is {result['witness_frames']} samples long, beyond the target "
                        f"depth {self.depth} (+{self.n_cycles} reset): a BMC backend bounded at the "
                        "depth reports NOT_REACHED_WITHIN_BOUND for it")
            return
        if rec["reach"] in ("UNREACHABLE", "NOT_REACHED_WITHIN_BOUND", "INCONSISTENT"):
            free = self.reach("fv_q3a_cov_free", "cover_unrestricted", bounded_ok=False)
            result["cover_unrestricted"] = self.summary(free)
            if free["reach"] in ("UNREACHABLE", "INCONSISTENT"):
                result["status"] = "PROVEN_UNREACHABLE"
                result["error"] = ("cover proven unreachable from any state under the assumptions"
                                   + (" (assumptions inconsistent)" if free["reach"] == "INCONSISTENT" else ""))
            else:
                result["status"] = "NOT_REACHED_WITHIN_BOUND"
                result["error"] = (f"no witness within {self.n_cycles}+{self.window} cycles after reset"
                                   + ("; reachable from a non-reset state" if free["reach"] == "COVERED" else ""))
            return
        result["status"], result["error"] = self.error_for(rec)

    def run_assume(self, result: dict[str, Any]) -> None:
        act = self.reach("fv_q3a_act", "assumption_activation")
        result["bmc"] = self.summary(act)
        if act["reach"] == "COVERED":
            result["status"] = "ASSUMED"
            tr = self.convert_trace(act, self.build_root / "trace.vcd")
            if tr:
                result["trace_vcd"] = rel_to(self.root, tr["vcd"])
                result["counterexample"] = self.cex_rows(tr, "COVERED", "assumption witness")
            return
        if act["reach"] == "INCONCLUSIVE":
            result["status"], result["error"] = self.error_for(act)
            return
        env = act if act["reach"] == "INCONSISTENT" else self.reach("fv_q3a_env_rst", "env_cover",
                                                                    bounded_ok=False)
        result["status"] = "VACUOUS"
        free = None
        if env["reach"] not in ("UNREACHABLE", "INCONSISTENT", "NOT_REACHED_WITHIN_BOUND"):
            free = self.reach("fv_q3a_act_free", "assumption_activation_unrestricted", bounded_ok=False)
        if env["reach"] in ("UNREACHABLE", "INCONSISTENT", "NOT_REACHED_WITHIN_BOUND"):
            result["error"] = "assumptions inconsistent"
        elif free and free["reach"] in ("UNREACHABLE", "INCONSISTENT"):
            result["error"] = "assumption guard is unreachable under the assumptions (complete)"
        else:
            result["error"] = (f"assumption guard never active within {self.n_cycles}+{self.window} cycles "
                               "after reset")
        result["vacuity_detail"] = {"status": "DETECTED", "reason": result["error"]}

    def execute(self) -> dict[str, Any]:
        design = self.design
        result: dict[str, Any] = {
            "id": self.pid, "kind": self.prop.get("kind"), "role": self.prop.get("role"),
            "mode": self.mode, "depth": self.depth,
            "reset_cycles": int(self.prop.get("reset_cycles") or design.get("reset_cycles")
                                or (design.get("reset") or {}).get("cycles") or 0),
            "timeout_s": self.timeout_s, "backend": self.cfg.get("name") or "q3aformal",
            "bmc": None, "induction": None, "counterexample": [], "status": "ERROR", "error": "",
            "elapsed_s": 0.0,
        }
        self.exe = resolve_executable(self.cfg)
        version = tool_version(self.exe)
        self.profile = PROFILE_P0
        provenance: dict[str, Any] = {"executable": self.exe, "version": version.get("json"),
                                      "features": version.get("features")}
        result["q3aformal"] = provenance
        try:
            self.setup()
            project, dut_text, chk_text, rel_sources, includes, defines = self.stage()
            parsed = parse_checker(chk_text)
            target = find_target(parsed["items"], self.pid)
            if target is None:
                raise Q3AConstructError(f"property {self.pid} not found in {rel_to(self.root, self.checker_src)}")
            if target["role"] != self.mode and not (self.mode == "assume" and target["role"] == "assume"):
                self.notes.append(f"checker role {target['role']} differs from harness mode {self.mode}")
                self.mode = target["role"]
            self.target_label = target["label"] or f"fv_q3a_target"
            target["label"] = self.target_label
            derived = [c for c in list(design.get("clock_entries") or design.get("clocks") or [])
                       + list(design.get("derived_clocks") or [])
                       if c.get("source") or c.get("source_signal") or c.get("divide_by")]
            if derived:
                c = derived[0]
                raise Q3AConstructError(
                    f"UNSUPPORTED_CONSTRUCT: derived clock {c.get('name') or c.get('signal')} (source "
                    f"{c.get('source') or c.get('source_signal')}, divide_by {c.get('divide_by')}). Q3AFORMAL requires every property "
                    "clock to resolve to a one-bit top-level input and rejects register-derived clocks "
                    "(tool: 'nested child property clock must resolve to a one-bit top-level input'); "
                    "treating it as a free clock would admit schedules the divider cannot produce, so the "
                    "adapter refuses instead.")
            self.resets = reset_specs(self.harness, self.prop)
            parsed["reset_signals"] = [r["signal"] for r in self.resets]
            self.n_cycles = max([int(self.prop.get("reset_cycles") or 0)] +
                                [r.get("hold", r["cycles"]) for r in self.resets] + [1])
            self.window = max(1, min(WINDOW_LIMIT, int(self.cfg.get("reset_window")
                                                       or max(32, 2 * self.depth))))
            # PDR accepts a sequence goal only when its final sample offset is at
            # most PDR_MAX_DEPTH_LIMIT: the reset prefix (one sample per element,
            # joined by ##1), the ##[0:window] search and the property's own
            # sequence span must fit together.
            prefix_len = max([r.get("hold", r["cycles"]) for r in self.resets] or [0])
            body_span = seq_span(split_property(target["inner"])[2]) or 0
            room = PDR_MAX_DEPTH_LIMIT - max(0, prefix_len - 1) - body_span
            if self.window > room:
                self.notes.append(f"reset-rooted search window {self.window} reduced to {max(1, room)}: "
                                  f"reset prefix {prefix_len} + sequence span {body_span} + window must "
                                  f"not exceed the PDR offset limit {PDR_MAX_DEPTH_LIMIT}")
                self.window = max(1, room)
            # Q3AFORMAL runs use a monotonic reset (reset once, then never again) by
            # default, whatever `scope.reset_plan` says: the adapter's `free` model does
            # not yet keep the reset sequencing and disable semantics of the SBY harness.
            # A free plan is therefore narrowed here; the note says so in every result.
            from fv_render import reset_plan_mode
            plan = reset_plan_mode({"reset_plan": (self.harness.get("formal") or {}).get("reset_plan")})
            reset_model = str(self.cfg.get("reset_model") or "monotonic")
            if plan == "free" and reset_model == "monotonic" and self.resets:
                self.notes.append(
                    "reset plan `free` narrowed to a monotonic reset on q3aformal: a reset asserted "
                    "again in mid-operation is not explored (covers of it end NOT_REACHED/UNREACHABLE; "
                    "SymbiYosys explores it)")
            assumptions: list[str] = []
            for i, it in enumerate(parsed["items"]):
                if it["role"] != "assume":
                    continue
                c, d, b = split_property(it["inner"])
                assumptions.append(_item_text(it["label"] or f"fv_q3a_asm_{i}", "assume", c, d, b))
            # One checker (and manifest) per check: helper monitors must not
            # enlarge the model of another check.
            def make_texts() -> dict[str, str]:
                return {lbl: checker_text(parsed, assumptions, self.helpers["helpers"], {lbl: item}, self.pid,
                                          self.helpers["aux"], self.helpers["toggles"],
                                          self.helpers["extra_ports"])
                        for lbl, item in self.helpers["items"].items()}
            self.helpers = build_helpers(target, self.resets, self.n_cycles, self.window, design,
                                         reset_model)
            texts = make_texts()
            casts = enum_port_casts(dut_text, str(design.get("top") or ""))
            self.profile, reasons = choose_profile(self.cfg, dut_text, "\n".join(texts.values()),
                                                   design, version, wrapper_casts=bool(casts))
            if self.profile == PROFILE_EVENT and reset_model == "monotonic" and self.resets:
                self.helpers = build_helpers(target, self.resets, self.n_cycles, self.window, design,
                                             reset_model, pulse_guard=True)
                texts = make_texts()
            if parsed.get("dropped_initials"):
                self.notes.append("initial values dropped for checker registers "
                                  + ", ".join(sorted(parsed["dropped_initials"]))
                                  + " (Q3AFORMAL has no initial-state construct; they start unconstrained "
                                  "like RTL state and are set by their reset / sampling before any witness)")
            write_text(project / "src" / "fv_q3a_top.sv",
                       wrapper_text(self.harness, parsed["ports"], self.helpers["extra_ports"],
                                    list(self.prop.get("oracle_inputs") or [])
                                    + list((self.harness.get("design") or {}).get("oracle_inputs") or []),
                                    casts=casts))
            requested_pdr = int(self.cfg.get("pdr_max_depth") or max(self.depth, 32))
            self.pdr_depth = max(1, min(PDR_MAX_DEPTH_LIMIT, requested_pdr))
            if requested_pdr > PDR_MAX_DEPTH_LIMIT:
                self.notes.append(f"PDR max-depth {requested_pdr} clamped to {PDR_MAX_DEPTH_LIMIT}")
            self.induction_k = max(1, min(BMC_FRAMES_LIMIT, int(self.cfg.get("induction_k") or self.depth)))
            self.memory_mib = default_memory_mib(self.cfg)
            self.manifests: dict[str, Path] = {}
            for lbl, text in texts.items():
                chk_rel = f"src/checker_{lbl}.sv"
                write_text(project / chk_rel, text)
                manifest_lines = ["Q3AFORMAL_PROJECT 2", f"top {TOP_MODULE}"]
                manifest_lines += defines + includes
                manifest_lines += [f'source systemverilog "{s}"' for s in rel_sources]
                manifest_lines += [f'source systemverilog "{chk_rel}"',
                                   'source systemverilog "src/fv_q3a_top.sv"',
                                   f"option profile {self.profile}"]
                self.manifests[lbl] = project / f"{lbl}.q3a"
                write_text(self.manifests[lbl], "\n".join(manifest_lines) + "\n")
                self.staged[chk_rel] = rel_to(self.root, project / chk_rel)
            self.staged["src/fv_q3a_top.sv"] = rel_to(self.root, project / "src" / "fv_q3a_top.sv")
            provenance.update({
                "profile": self.profile, "profile_reasons": reasons,
                "engine": self.engine, "pdr_max_depth": self.pdr_depth,
                "manifest": rel_to(self.root, self.manifests[self.target_label])
                if self.target_label in self.manifests else None,
                "manifests": {k: rel_to(self.root, v) for k, v in self.manifests.items()},
                "parameters": design.get("parameters") or {},
                "defines": defines,
                "source_selection": getattr(self, "source_selection", None),
            })
            result["reset_model"] = {
                "policy": reset_model,
                "resets": self.resets, "reset_cycles": self.n_cycles, "window": self.window,
                "initial_state": "unconstrained (Q3AFORMAL has no initial-state construct)",
                "assertions": "checked from the second sample; unbounded PROVEN over-approximates the "
                              "reset-sequenced harness",
                "covers_and_witnesses": "every reset held active for its own `cycles` edges of its own "
                                        f"clock, then released; scenario within {self.window} further "
                                        "samples of the check clock",
                "per_domain_prefix": [
                    {"reset": r["signal"], "active": r["active"], "clock": r["clock"],
                     "cycles": r["cycles"], "release_after": r.get("release_after") or [],
                     "held_for_check_samples": r.get("hold", r["cycles"]),
                     "counted_in": r["clock"] + (" (own clock, observed from the check clock through a "
                                                 "toggle flop)" if r["clock"] != clock_parts(
                                                     self.helpers["check_clock"])[1] else " (check clock)")}
                    for r in self.resets],
                "fail_recheck": "a counterexample must show each domain's first `cycles` edges with its "
                                "reset active, otherwise a reset-rooted variant is re-checked",
            }
            if self.helpers.get("cross_domain"):
                xd = self.helpers["cross_domain"]
                result["cross_domain"] = {
                    "source_clock": xd["src_clock"], "destination_clock": xd["dst_clock"],
                    "trigger": xd["trigger"], "response": xd["response"],
                    "window_dst_edges": [xd["lo"] + 1, xd["hi"] + 1],
                    "encoding": "oracle-picked attempt; source toggle seen at the first destination edge "
                                "strictly after the trigger; window asserted in the destination clock; "
                                "attempts in the first destination interval after time 0 are not checked",
                }
            if self.mode == "assert":
                self.run_assert(result)
            elif self.mode == "cover":
                self.run_cover(result)
            else:
                self.run_assume(result)
        except Q3AConstructError as exc:
            msg = str(exc)
            result["status"] = "ERROR"
            result["error"] = msg if msg.startswith("UNSUPPORTED_CONSTRUCT") else f"SETUP_ERROR: {msg}"
        main = next((p for p in self.phases if p.get("kind") in ("proof", "bounded", "induction")
                     and p.get("json")), None)
        js = (main or {}).get("json") or {}
        provenance["run_configuration"] = js.get("run_configuration") or self._event_run_config(main)
        proven = next((p for p in self.phases if p.get("status") in ("PROVEN", "UNREACHABLE")), None)
        if proven:
            pj = proven.get("json") or {}
            provenance["certificate_model_sha256"] = (pj.get("certificate") or {}).get("model_sha256") \
                or pj.get("certificate_model_sha256")
            provenance["certificate"] = pj.get("certificate") or {
                k: pj.get(k) for k in ("certificate_model_sha256", "run_configuration_sha256", "obligations")
                if pj.get(k) is not None}
        if result.get("proof_verification"):
            provenance["proof_verification"] = result["proof_verification"]
        result["phases"] = [{k: v for k, v in p.items() if k not in ("json",)} | {
            "tool_json": {k: v for k, v in (p.get("json") or {}).items()
                          if k in ("status", "exit_code", "properties", "global_step", "global_frames",
                                   "witness_revalidated", "resource_limit", "elapsed_ms", "domain")}}
            for p in self.phases]
        if self.notes:
            result["notes"] = self.notes
        if result.get("trace_vcd") and not any(str(r).startswith("trace_vcd:") for r in result["counterexample"]):
            result["counterexample"].insert(0, f"trace_vcd: {result['trace_vcd']}")
        result["elapsed_s"] = round(time.monotonic() - self.started, 3)
        if result["status"] in ("ERROR", "TIMEOUT") and not result.get("error"):
            result["error"] = "q3aformal produced no conclusive result"
        return result

    def _event_run_config(self, rec: dict[str, Any] | None) -> dict[str, Any] | None:
        if not rec:
            return None
        ev = rec.get("evidence_dir")
        if ev and (Path(ev) / "run-configuration.json").is_file():
            try:
                return json.loads((Path(ev) / "run-configuration.json").read_text(encoding="utf-8"))
            except Exception:
                pass
        js = rec.get("json") or {}
        keep = {k: js.get(k) for k in ("profile", "property", "model_input_sha256", "source_set_sha256",
                                       "manifest_sha256", "schedule") if js.get(k) is not None}
        return keep or None


def run_property(harness: dict[str, Any], prop: dict[str, Any], cfg: dict[str, Any],
                 depth: int | None = None, timeout_s: int | None = None,
                 induction: bool | None = None, quiet: bool = False) -> dict[str, Any]:
    return _Run(harness, prop, cfg, depth, timeout_s, induction, quiet).execute()
