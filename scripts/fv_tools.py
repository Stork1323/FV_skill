"""Tool configuration and backend selection.

The skill does not hard-code a prover.  ``formal/tools.json`` names the default
backend and holds one configuration object per backend.  The checked-in default
is Q3AFORMAL; SymbiYosys and Yosys remain available alternatives, and a generic
``command`` backend connects commercial tools such as VC Formal.

Configuration is data, not code.  A commercial backend is described by the
command to run, the files it consumes and regular expressions that classify its
output.  This keeps proprietary tool names and licence wrappers out of the
skill scripts.
"""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    project_root,
    read_json,
    rel_to,
    run_cmd,
    sha256_file,
    write_json,
)

TOOLS_SCHEMA_VERSION = "1.0"
DEFAULT_BACKEND = "q3aformal"
# The RTL frontend reads the RTL for the interface, the module inventory and the
# clock/reset/CDC analysis.  Q3AFORMAL is the default; Yosys is an alternative.
DEFAULT_FRONTEND = "q3aformal"
FRONTENDS = ("q3aformal", "yosys")

# The command backend is intentionally generic.  The VC Formal entry is a
# template: fill `command` with the site's invocation and `result_pattern` with
# the line its log prints for PASS/FAIL.  It is disabled until `command` is set.
DEFAULT_TOOLS: dict[str, Any] = {
    "schema_version": TOOLS_SCHEMA_VERSION,
    "default": DEFAULT_BACKEND,
    "frontend": DEFAULT_FRONTEND,
    "backends": {
        "q3aformal": {
            "kind": "q3aformal",
            "description": "Q3AFORMAL manifest-driven formal verification (default)",
            "executable": "q3aformal-sourcecheck",
            "engine": "pdr",
            "profile": "Q3A-P0-R0.9.1",
            "timeout_s": 300,
            "profile_auto": True,
            "reset_model": "monotonic",
            "event_bmc_frames": 16,
            "frontend_cross_check": True,
        },
        "symbiyosys": {
            "kind": "symbiyosys",
            "description": "SymbiYosys (sby) with the smtbmc engine",
            "executable": "sby",
            "engine": "smtbmc",
            "timeout_s": 300,
        },
        "yosys": {
            "kind": "yosys",
            "description": "Direct Yosys SAT, shipped as the dependency-free fallback",
            "executable": "yosys",
            "timeout_s": 300,
        },
        "vc_formal": {
            "kind": "command",
            "description": "VC Formal or any commercial prover, via a command template",
            "enabled": False,
            "executable": "vc_fv",
            "command": [],
            "script_template": "",
            "script_extension": ".tcl",
            "result_pattern": r"^(?:RESULT|STATUS)\s*[:=]\s*(?P<status>PROVEN|PASS|FAIL|ERROR|TIMEOUT)\b",
            "status_map": {
                "PROVEN": "PROVEN",
                "PASS": "BMC_PASS",
                "FAIL": "FAIL",
                "ERROR": "ERROR",
                "TIMEOUT": "TIMEOUT",
            },
            "timeout_s": 300,
        },
    },
}


def tools_path(manifest: dict[str, Any]) -> Path:
    return Path(manifest["_paths"]["tools"])


def ensure_tools(manifest: dict[str, Any], force: bool = False) -> Path:
    """Create formal/tools.json with the Q3AFORMAL default if it is missing."""
    path = tools_path(manifest)
    if path.is_file() and not force:
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, DEFAULT_TOOLS)
    return path


def load_tools(manifest: dict[str, Any], create: bool = True) -> dict[str, Any]:
    path = tools_path(manifest)
    if not path.is_file():
        if not create:
            raise FvError(
                f"tool configuration not found: {path}\n"
                "run `fv.py init` (or `fv.py tools --design ...`) to create it"
            )
        ensure_tools(manifest)
    tools = read_json(path)
    if not isinstance(tools, dict):
        raise FvError(f"{path}: tool configuration must be a JSON object")
    if tools.get("schema_version") != TOOLS_SCHEMA_VERSION:
        raise FvError(
            f"{path}: unsupported tools schema {tools.get('schema_version')!r}; "
            f"expected {TOOLS_SCHEMA_VERSION!r}"
        )
    backends = tools.get("backends")
    if not isinstance(backends, dict) or not backends:
        raise FvError(f"{path}: `backends` must be a non-empty object")
    # Normalise in memory only.  A committed tools.json is user configuration:
    # the skill never rewrites it behind the user's back.
    if "q3aformal" not in backends:
        backends["q3aformal"] = dict(DEFAULT_TOOLS["backends"]["q3aformal"])
    if not tools.get("default"):
        tools["default"] = DEFAULT_BACKEND
    if tools["default"] not in backends:
        raise FvError(
            f"{path}: default backend {tools['default']!r} is not in `backends` "
            f"({', '.join(sorted(backends))})"
        )
    return tools


def backend_name(manifest: dict[str, Any], tools: dict[str, Any],
                 override: str | None = None) -> str:
    """CLI override > design.json formal.backend > tools.json default.

    The tools default is Q3AFORMAL.  An explicit choice (CLI or design.json) is
    always honoured; the skill never silently switches to another backend.
    """
    if override and override != "auto":
        name = override
    else:
        manifest_backend = (manifest.get("_formal") or {}).get("backend") or "auto"
        name = tools.get("default") if manifest_backend == "auto" else manifest_backend
    if name not in (tools.get("backends") or {}):
        raise FvError(
            f"unknown formal backend {name!r}; configured backends: "
            + ", ".join(sorted(tools.get("backends") or {}))
        )
    return str(name)


def backend_config(tools: dict[str, Any], name: str) -> dict[str, Any]:
    cfg = (tools.get("backends") or {}).get(name)
    if not isinstance(cfg, dict):
        raise FvError(f"backend {name!r} has no configuration object")
    cfg = dict(cfg)
    cfg.setdefault("kind", name)
    cfg["name"] = name
    return cfg


Q3AFORMAL_NAMES = ("q3aformal-sourcecheck", "q3aformal")


def _q3aformal_search_dirs(cfg: dict[str, Any]) -> list[Path]:
    dirs: list[Path] = []
    for raw in cfg.get("search_paths") or []:
        dirs.append(Path(os.path.expanduser(str(raw))))
    home = os.environ.get("Q3AFORMAL_HOME")
    if home:
        dirs += [Path(home) / "bin", Path(home)]
    return dirs


def executable(cfg: dict[str, Any]) -> str | None:
    exe = cfg.get("executable")
    if not exe:
        return None
    exe = os.path.expanduser(str(exe))
    if cfg.get("kind") != "q3aformal":
        return shutil.which(exe)
    # Q3AFORMAL: an explicit path wins, then the configured search paths and
    # Q3AFORMAL_HOME, and only then PATH.  The frontend and the backend use this
    # same resolution, so they always run the same build.
    if os.sep in exe:
        return exe if os.path.isfile(exe) and os.access(exe, os.X_OK) else None
    for d in _q3aformal_search_dirs(cfg):
        for name in (exe, *Q3AFORMAL_NAMES):
            cand = d / name
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    for name in (exe, *Q3AFORMAL_NAMES):
        found = shutil.which(name)
        if found:
            return found
    return None


def available(cfg: dict[str, Any]) -> bool:
    if cfg.get("kind") == "command" and cfg.get("enabled") is False:
        return False
    if cfg.get("kind") == "command" and not cfg.get("command"):
        return False
    return executable(cfg) is not None


def describe(manifest: dict[str, Any], tools: dict[str, Any],
             override: str | None = None) -> dict[str, Any]:
    name = backend_name(manifest, tools, override)
    cfg = backend_config(tools, name)
    exe = executable(cfg)
    return {
        "name": name,
        "kind": cfg.get("kind"),
        "description": cfg.get("description"),
        "executable": cfg.get("executable"),
        "path": exe,
        "available": available(cfg),
        "config": cfg,
    }


def tools_hash(manifest: dict[str, Any]) -> str:
    path = tools_path(manifest)
    return sha256_file(path) if path.is_file() else ""


def backend_version(cfg: dict[str, Any]) -> str:
    """Best-effort version string; never fails a run."""
    exe = executable(cfg)
    if not exe:
        return ""
    kind = cfg.get("kind")
    flags = ["--version"]
    if kind == "yosys":
        flags = ["-V"]
    try:
        res = run_cmd([exe, *flags], cwd=Path(exe).parent, timeout_s=15)
        text = " ".join((res.get("output") or "").split())
        return text[:4000]
    except Exception:
        return ""


# -- RTL frontend ----------------------------------------------------------------------------------

def _tools_for(manifest: dict[str, Any]) -> dict[str, Any]:
    """tools.json when it exists (never created here), else the defaults."""
    try:
        path = tools_path(manifest)
        if path.is_file():
            data = read_json(path)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return DEFAULT_TOOLS


def frontend_name(manifest: dict[str, Any], override: str | None = None) -> str:
    """CLI/env override > design.json formal.frontend > tools.json frontend > q3aformal."""
    name = override or os.environ.get("FV_FRONTEND") or ""
    if not name:
        formal = manifest.get("_formal") or manifest.get("formal") or {}
        name = str(formal.get("frontend") or "")
    if not name or name == "auto":
        name = str(_tools_for(manifest).get("frontend") or DEFAULT_FRONTEND)
    if name not in FRONTENDS:
        raise FvError(f"unknown RTL frontend {name!r}; choose one of: {', '.join(FRONTENDS)}")
    return name


def frontend_config(manifest: dict[str, Any]) -> dict[str, Any]:
    tools = _tools_for(manifest)
    row = (tools.get("backends") or {}).get("q3aformal") or DEFAULT_TOOLS["backends"]["q3aformal"]
    cfg = dict(DEFAULT_TOOLS["backends"]["q3aformal"])
    cfg.update(row if isinstance(row, dict) else {})
    cfg["kind"] = "q3aformal"
    cfg["name"] = "q3aformal"
    return cfg


def frontend_executable(manifest: dict[str, Any]) -> str:
    """The Q3AFORMAL executable for the frontend, or a user decision (exit 3)."""
    cfg = frontend_config(manifest)
    exe = executable(cfg)
    if exe:
        return exe
    yosys_ok = shutil.which("yosys") is not None
    tools = _tools_for(manifest)
    try:
        backend_opts = backend_decision(manifest, tools, "q3aformal")["options"]
    except Exception:
        backend_opts = []
    frontend_hint = ' Q3AFORMAL also reads the RTL: set "formal": {"frontend": "yosys"} as well.'
    options: list[dict[str, Any]] = [{
        "id": "install_q3aformal", "label": "Install Q3AFORMAL (default RTL frontend and backend)",
        "action": ("Install/build Q3AFORMAL and put `q3aformal-sourcecheck` (or `q3aformal`) "
                   "on PATH, or set Q3AFORMAL_HOME / tools.json backends.q3aformal.search_paths; "
                   "then re-run the same command.")}]
    options.append({"id": "frontend_yosys", "label": "Read the RTL with Yosys instead",
                    "available": yosys_ok,
                    "action": ('Set "formal": {"frontend": "yosys"} in formal/design.json (or `init '
                               '--frontend yosys`), then re-run.')})
    for opt in backend_opts:
        if opt.get("id") == "install_q3aformal":
            continue
        options.append({**opt, "action": opt["action"] + frontend_hint})
    decision = {
        "schema_version": "1.0",
        "status": "USER_DECISION_REQUIRED",
        "role": "frontend",
        "backend": "q3aformal",
        "reason": _unavailable_reason(cfg),
        "rule": ("The agent must ask the user which option to take. It must not install "
                 "tools, switch backend or switch the frontend on its own."),
        "options": options,
    }
    try:
        out = Path(manifest["_paths"]["reports"]) / "backend_decision.json"
        write_json(out, decision)
        decision["artifact"] = rel_to(project_root(manifest), out)
    except Exception:
        pass
    raise BackendUnavailable(format_decision(decision), decision)


class BackendUnavailable(FvError):
    """The selected backend cannot run.  This is a user decision, never a fallback.

    The CLI exits with code 3 and prints the options; the agent must ask the
    user which one to take (install the tool, or switch backend explicitly).
    """

    def __init__(self, message: str, decision: dict[str, Any]):
        super().__init__(message)
        self.decision = decision


EXIT_BACKEND_UNAVAILABLE = 3


def _unavailable_reason(cfg: dict[str, Any]) -> str:
    kind = cfg.get("kind")
    if kind == "command" and cfg.get("enabled") is False:
        return "the backend is disabled in formal/tools.json (enabled=false)"
    if kind == "command" and not cfg.get("command"):
        return "the backend has no `command` template in formal/tools.json"
    tried = [str(cfg.get("executable"))]
    if kind == "q3aformal":
        tried += [n for n in Q3AFORMAL_NAMES if n not in tried]
        where = ", ".join(str(d) for d in _q3aformal_search_dirs(cfg)) or "Q3AFORMAL_HOME unset"
        return f"no executable found on PATH (tried {', '.join(tried)}; search dirs: {where})"
    return f"executable {cfg.get('executable')!r} not found on PATH"


def backend_decision(manifest: dict[str, Any], tools: dict[str, Any],
                     name: str) -> dict[str, Any]:
    """Describe the unavailable backend and the options the user can choose."""
    cfg = backend_config(tools, name)
    options: list[dict[str, Any]] = []
    if cfg.get("kind") == "q3aformal" or name == "q3aformal":
        options.append({
            "id": "install_q3aformal",
            "label": "Install Q3AFORMAL (default backend)",
            "action": ("Install/build Q3AFORMAL and put `q3aformal-sourcecheck` (or `q3aformal`) "
                       "on PATH, or set Q3AFORMAL_HOME / tools.json backends.q3aformal.search_paths; "
                       "then re-run the same command."),
        })
    for alt, row in (tools.get("backends") or {}).items():
        if alt == name or not isinstance(row, dict):
            continue
        acfg = backend_config(tools, alt)
        ok = available(acfg)
        if acfg.get("kind") == "command":
            action = (f"Configure `{alt}` in formal/tools.json (enabled=true, command, "
                      "script_template, result_pattern verified on known PASS/FAIL logs), "
                      f"then re-run with `--backend {alt}`.")
            label = f"Use commercial/command backend `{alt}`"
        else:
            action = f"Re-run with `--backend {alt}` (or set formal.backend in design.json)."
            label = f"Switch to `{alt}`"
        options.append({"id": f"switch_{alt}", "label": label, "backend": alt,
                        "available": ok, "action": action})
    return {
        "schema_version": "1.0",
        "status": "USER_DECISION_REQUIRED",
        "backend": name,
        "reason": _unavailable_reason(cfg),
        "rule": ("The agent must ask the user which option to take. It must not install "
                 "tools, switch backend, or report any verification result on its own."),
        "options": options,
    }


def format_decision(decision: dict[str, Any]) -> str:
    role = "RTL frontend" if decision.get("role") == "frontend" else "formal backend"
    lines = [
        f"BACKEND_UNAVAILABLE: {role} {decision['backend']!r} cannot run: "
        f"{decision['reason']}.",
        "USER DECISION REQUIRED - ask the user; do not choose automatically:",
    ]
    for i, opt in enumerate(decision.get("options") or [], 1):
        avail = ""
        if "available" in opt:
            avail = " [available]" if opt["available"] else " [not available here]"
        lines.append(f"  {i}. {opt['label']}{avail}: {opt['action']}")
    return "\n".join(lines)


def ensure_runnable(manifest: dict[str, Any], tools: dict[str, Any],
                    name: str) -> dict[str, Any]:
    """Return the backend config, or raise BackendUnavailable (never falls back)."""
    cfg = backend_config(tools, name)
    if not available(cfg):
        decision = backend_decision(manifest, tools, name)
        try:
            out = Path(manifest["_paths"]["reports"]) / "backend_decision.json"
            write_json(out, decision)
            decision["artifact"] = rel_to(project_root(manifest), out)
        except Exception:
            pass
        raise BackendUnavailable(format_decision(decision), decision)
    try:
        stale = Path(manifest["_paths"]["reports"]) / "backend_decision.json"
        if stale.is_file():
            stale.unlink()
    except Exception:
        pass
    return cfg


def validate_tools(tools: dict[str, Any], path: Path) -> list[str]:
    errors: list[str] = []
    for name, cfg in (tools.get("backends") or {}).items():
        if not isinstance(cfg, dict):
            errors.append(f"{path}: backend {name!r} must be an object")
            continue
        kind = cfg.get("kind")
        if kind not in ("yosys", "symbiyosys", "q3aformal", "command"):
            errors.append(f"{path}: backend {name!r} has unknown kind {kind!r}")
        if kind == "command":
            cmd = cfg.get("command")
            if cmd is not None and not isinstance(cmd, (list, str)):
                errors.append(f"{path}: backend {name!r} command must be a list or a string")
            try:
                re.compile(str(cfg.get("result_pattern") or ""))
            except re.error as exc:
                errors.append(f"{path}: backend {name!r} result_pattern is invalid: {exc}")
    return errors
