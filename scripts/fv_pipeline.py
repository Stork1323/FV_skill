"""Ordered pipeline state.

Every step records the hashes of its inputs and outputs in
``formal/state/pipeline.json``.  The pipeline command uses this record to
refuse a run whose contract or bundle changed underneath it; individual
commands record their step so `fv.py status` shows what is current and what is
stale.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fv_common import (
    FvError,
    project_root,
    read_json,
    rel_to,
    sha256_file,
    sha256_obj,
    sha256_paths,
    write_json,
)

PIPELINE_SCHEMA_VERSION = "1.0"
STEPS = ("rules", "extract", "contract", "render", "run", "review", "regress")
STEP_INPUTS: dict[str, tuple[str, ...]] = {
    "rules": ("spec_markdown", "tools", "design"),
    "extract": ("spec_markdown", "requirements", "rules"),
    "contract": ("requirements", "extraction", "bundle", "contract", "rules"),
    "render": ("contract", "bundle", "requirements", "rules", "tools"),
    "run": ("bundle", "contract", "rules", "tools"),
    "review": ("results", "contract"),
    "regress": ("results", "contract"),
}
OUTPUT_KEYS: dict[str, tuple[str, ...]] = {
    "rules": ("rules",),
    "extract": ("requirements", "extraction", "questions"),
    "contract": ("contract",),
    "render": ("sva",),
    "run": ("results", "reports"),
    "review": ("review",),
    "regress": ("reports",),
}


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def state_path(manifest: dict[str, Any]) -> Path:
    return Path(manifest["_paths"]["state"])


def load(manifest: dict[str, Any]) -> dict[str, Any]:
    path = state_path(manifest)
    if not path.is_file():
        return {"schema_version": PIPELINE_SCHEMA_VERSION, "updated_at": None, "steps": {}}
    data = read_json(path)
    if not isinstance(data, dict) or not isinstance(data.get("steps"), dict):
        raise FvError(f"{path}: invalid pipeline state")
    return data


def _file_info(manifest: dict[str, Any], key: str) -> dict[str, Any] | None:
    paths = manifest["_paths"]
    if key == "design":
        path = Path(manifest["_path"])
    elif key == "spec_markdown":
        spec = manifest.get("spec") or {}
        raw = spec.get("markdown") or "spec/spec.md"
        path = Path(raw)
        if not path.is_absolute():
            path = project_root(manifest) / raw
    elif key in paths:
        path = Path(paths[key])
    else:
        return None
    if path.is_dir():
        files = sorted(p for p in path.rglob("*") if p.is_file())
        return {"path": str(path), "kind": "dir", "files": len(files),
                "sha256": sha256_paths(files) if files else ""}
    if not path.is_file():
        return {"path": str(path), "exists": False}
    return {"path": str(path), "exists": True, "sha256": sha256_file(path)}


def fingerprints(manifest: dict[str, Any], step: str,
                 direction: str = "inputs") -> dict[str, Any]:
    keys = STEP_INPUTS.get(step, ()) if direction == "inputs" else OUTPUT_KEYS.get(step, ())
    out: dict[str, Any] = {}
    for key in keys:
        info = _file_info(manifest, key)
        if info is not None:
            out[key] = info
    return out


def record(manifest: dict[str, Any], step: str, status: str = "ok",
           extra: dict[str, Any] | None = None) -> dict[str, Any]:
    allowed = set(STEPS) | {"extract_approval", "sva_approval"}
    if step not in allowed:
        raise FvError(f"unknown pipeline step {step!r}")
    state = load(manifest)
    state["schema_version"] = PIPELINE_SCHEMA_VERSION
    state["updated_at"] = _now()
    state["steps"][step] = {
        "status": status,
        "timestamp": _now(),
        "inputs": fingerprints(manifest, step, "inputs"),
        "outputs": fingerprints(manifest, step, "outputs"),
        "extra": extra or {},
    }
    write_json(state_path(manifest), state)
    return state


def _stale(entry: dict[str, Any], current: dict[str, Any]) -> str:
    for key, old in (entry.get("inputs") or {}).items():
        new = current.get(key) or {}
        if bool(old.get("exists")) != bool(new.get("exists")):
            return f"input {key} changed presence"
        if old.get("sha256") and old.get("sha256") != new.get("sha256"):
            return f"input {key} changed"
    return ""


def status(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    state = load(manifest)
    out: list[dict[str, Any]] = []
    for step in STEPS:
        entry = (state.get("steps") or {}).get(step)
        current = fingerprints(manifest, step, "inputs")
        if not entry:
            out.append({"step": step, "status": "missing", "stale": False,
                        "reason": "not run"})
            continue
        reason = _stale(entry, current)
        out.append({
            "step": step,
            "status": "stale" if reason else entry.get("status", "unknown"),
            "stale": bool(reason),
            "reason": reason or "current",
            "timestamp": entry.get("timestamp"),
        })
    return out


def require(manifest: dict[str, Any], step: str,
            allow_missing_contract: bool = False) -> list[str]:
    """Errors that make an ordered run of ``step`` unsafe."""
    errors: list[str] = []
    rows = {r["step"]: r for r in status(manifest)}
    for previous in STEPS[:STEPS.index(step)]:
        row = rows[previous]
        if row["status"] in ("missing", "stale"):
            if allow_missing_contract and previous == "contract" and row["status"] == "missing":
                continue
            errors.append(f"{previous} is {row['status']}: {row['reason']}")
    return errors


def extraction_digest(path: Path) -> str:
    """Hash the reviewable meaning of an extraction, not volatile metadata.

    ``requirements.json`` is regenerated on every extract.  Its timestamp and
    the extraction-file hash would otherwise invalidate a human approval that
    still refers to exactly the same requirements.
    """
    doc = read_json(path)
    if isinstance(doc, dict):
        doc = dict(doc)
        doc.pop("generated_at", None)
        design = doc.get("design")
        if isinstance(design, dict):
            design = dict(design)
            design.pop("extraction_sha256", None)
            design.pop("rules_sha256", None)
            doc["design"] = design
    return sha256_obj(doc)


def check_extraction_approval(manifest: dict[str, Any],
                              strict: bool = False) -> dict[str, Any]:
    """Legacy extraction approval check.

    Extraction review is no longer a compulsory gate. The function remains for
    backward compatibility and returns informational status when an approval
    file exists.
    """
    root = project_root(manifest)
    spec_dir = Path(manifest["_paths"].get("spec_dir", root / "formal" / "spec"))
    approval_path = spec_dir / "extraction_approval.json"
    if not approval_path.is_file():
        return {"approved": False, "legacy": True, "required": False,
                "reason": "extraction approval is not required; review generated SVA/properties instead"}
    approval = read_json(approval_path)
    if isinstance(approval, dict):
        approval = dict(approval)
        approval.setdefault("legacy", True)
        approval.setdefault("required", False)
        return approval
    return {"approved": False, "legacy": True, "required": False}


def sva_digest(manifest: dict[str, Any]) -> dict[str, str]:
    """Hash the human-reviewable generated SVA/properties artifacts.

    The digest binds the contract properties and rendered/generated SVA files so
    a human approval cannot be reused after properties or generated SVA change.
    """
    root = project_root(manifest)
    paths = manifest.get("_paths", {})
    contract_path = Path(paths.get("contract", root / "formal/schemas/formal_contract.json"))
    gen_dir = Path(paths.get("sva", root / "formal/src/generated")) / "generated"
    manifest_path = gen_dir / "fv_manifest.json"
    if not contract_path.is_file():
        raise FvError(
            "SVA approval requires formal/schemas/formal_contract.json; "
            "write/validate the contract first")
    if not manifest_path.is_file():
        raise FvError(
            "SVA approval requires rendered SVA (missing formal/src/generated/generated/fv_manifest.json). "
            "Run render first")

    gen_manifest = read_json(manifest_path)
    files: dict[str, str] = {}
    for raw in gen_manifest.get("generated_files") or []:
        p = (root / str(raw)).resolve()
        if not p.is_file():
            # A missing generated file must not silently drop out of the digest.
            raise FvError(f"generated SVA file listed in fv_manifest.json is missing: {raw}; "
                          "re-run render")
        files[str(raw)] = sha256_file(p)
    # Include manifest itself.
    files[rel_to(root, manifest_path)] = sha256_file(manifest_path)

    catalog_json = Path(paths.get("reports", root / "formal/reports")) / "sva_catalog.json"
    catalog_md = Path(paths.get("reports", root / "formal/reports")) / "sva_catalog.md"
    catalog_sha = sha256_file(catalog_json) if catalog_json.is_file() else ""
    catalog_md_sha = sha256_file(catalog_md) if catalog_md.is_file() else ""

    contract_sha = sha256_file(contract_path)
    digest = sha256_obj({
        "contract_sha256": contract_sha,
        "generated_files": files,
    })
    return {
        "digest": digest,
        "contract_sha256": contract_sha,
        "manifest_sha256": sha256_file(manifest_path),
        "catalog_json_sha256": catalog_sha,
        "catalog_md_sha256": catalog_md_sha,
        "generated_files": str(len(files)),
    }


def check_sva_approval(manifest: dict[str, Any], strict: bool = False) -> dict[str, Any]:
    """Compulsory human gate for generated SVA/properties.

    Humans review the SVA catalog/generated SVA/properties before formal run or
    signoff. The approval is bound to the current contract and rendered SVA
    artifacts.
    """
    import os
    root = project_root(manifest)
    spec_dir = Path(manifest["_paths"].get("spec_dir", root / "formal" / "spec"))
    approval_path = spec_dir / "sva_approval.json"
    if os.environ.get("FV_PREVIEW_RUN") == "1":
        # `analyze --run`: the pre-review run that shows the reviewer which SVA hold.
        # It is labelled as a preview everywhere and is never signoff evidence.
        return {"approved": False, "reviewer": "", "reviewed_at": "", "sva_digest": "",
                "preview": True}
    if not approval_path.is_file() and os.environ.get("FV_ALLOW_MISSING_SVA_APPROVAL") == "1":
        # Test-only bypass.  Results produced this way are never signoff-ready
        # (compute_signoff blocks on `sva_approval_bypassed`).
        return {"approved": False, "reviewer": "TEST_BYPASS", "reviewed_at": "",
                "sva_digest": "", "test_bypass": True}
    if not approval_path.is_file():
        raise FvError(
            "COMPULSORY HUMAN GATE: missing SVA/properties approval. "
            "A human reviewer reads formal/reports/sva_catalog.md (and summary.md), then runs "
            "fv.py approve-sva --design <design.json> --reviewer <name>. "
            "An agent must not run it; ask the user.")
    approval = read_json(approval_path)
    if not isinstance(approval, dict) or approval.get("approved") is not True:
        raise FvError("COMPULSORY HUMAN GATE: sva_approval.json exists but approved is not true.")
    if not str(approval.get("reviewer") or "").strip():
        raise FvError("COMPULSORY HUMAN GATE: sva_approval.json requires reviewer.")
    if strict and not str(approval.get("reviewed_at") or "").strip():
        raise FvError("COMPULSORY HUMAN GATE: sva_approval.json requires reviewed_at for signoff.")

    current = sva_digest(manifest)
    ap_digest = str(approval.get("sva_digest") or "")
    if not ap_digest:
        if strict:
            raise FvError(
                "COMPULSORY HUMAN GATE: SVA approval does not bind generated SVA/properties; "
                "re-run approve-sva.")
        raise FvError(
            "COMPULSORY HUMAN GATE: sva_approval.json missing sva_digest; "
            "re-run approve-sva.")
    if ap_digest != current["digest"]:
        raise FvError(
            "COMPULSORY HUMAN GATE: generated SVA/properties changed since approval "
            f"(sva_digest {ap_digest!r} != {current['digest']!r}). "
            "Review the SVA catalog/properties and re-run approve-sva.")
    return approval


def summary(manifest: dict[str, Any]) -> dict[str, Any]:
    rows = status(manifest)
    return {
        "overall": ("STALE" if any(r["status"] == "stale" for r in rows)
                    else "INCOMPLETE" if any(r["status"] == "missing" for r in rows)
                    else "CURRENT"),
        "steps": rows,
    }


def markdown(manifest: dict[str, Any]) -> str:
    doc = summary(manifest)
    rows = status(manifest)
    lines = [
        "# Formal pipeline state",
        "",
        f"- **Overall:** **{doc['overall']}**",
        "",
        "| Step | Status | Detail | Timestamp |",
        "|---|---|---|---|",
    ]
    for row in rows:
        lines.append(f"| `{row['step']}` | **{row['status']}** | "
                     f"{row['reason']} | {row.get('timestamp') or ''} |")
    lines.append("")
    return "\n".join(lines)


def _fail(manifest: dict[str, Any], step: str, message: str,
          extra: dict[str, Any] | None = None) -> dict[str, Any]:
    entry = {"error": message}
    if extra:
        entry.update(extra)
    record(manifest, step, status="failed", extra=entry)
    return {
        "overall": "FAIL",
        "failed_step": step,
        "error": message,
        "steps": status(manifest),
    }


def run(manifest: dict[str, Any], *, contract: str | Path | None = None,
        depth: int | None = None, timeout_s: int | None = None,
        jobs: int | None = None, induction: bool | None = None,
        baseline: str | Path | None = None, update_baseline: bool = False,
        no_regress: bool = False, force: bool = False, strict: bool = False,
        allow_review_errors: bool = False,
        quiet: bool = False, backend: str | None = None) -> dict[str, Any]:
    """Execute the ordered pipeline and record every step.

    The order is fixed: rules -> extract -> contract -> render -> run ->
    review -> regress.  A step failure is recorded and stops the pipeline,
    except that a verification failure still runs the review and regression so
    the report is complete.
    """
    from fv_common import FvError, project_root, read_json
    from fv_bundle import prepare
    from fv_contract import validate_design
    from fv_extract import extract as extract_spec
    from fv_render import render
    from fv_review import review as review_results, write_review
    from fv_rules import ensure_consistent as ensure_rules_consistent
    from fv_run import run_all

    # -- backend preflight --------------------------------------------------------------------
    # Fail fast, before any LLM-authored artifact is consumed, when the selected
    # backend (Q3AFORMAL by default) cannot run.  BackendUnavailable is a user
    # decision: it propagates to the CLI (exit 3) instead of becoming a failed step.
    from fv_tools import BackendUnavailable, backend_name, ensure_runnable, load_tools
    tools_cfg = load_tools(manifest)
    try:
        ensure_runnable(manifest, tools_cfg, backend_name(manifest, tools_cfg, backend))
    except BackendUnavailable:
        record(manifest, "run", status="failed", extra={"reason": "backend unavailable"})
        raise

    # -- rules --------------------------------------------------------------------------------
    if not quiet:
        print("pipeline: rules")
    try:
        rules = ensure_rules_consistent(manifest, quiet=True)
    except FvError as exc:
        return _fail(manifest, "rules", str(exc))
    record(manifest, "rules", extra={"rules_sha256": rules.get("rules_sha256"),
                                     "files": len(rules.get("files") or {})})

    # -- extract ------------------------------------------------------------------------------
    if not quiet:
        print("pipeline: extract")
    try:
        extraction = extract_spec(manifest, quiet=True)
    except FvError as exc:
        return _fail(manifest, "extract", str(exc))
    if extraction.get("errors"):
        return _fail(manifest, "extract", "requirement extraction has errors",
                     {"errors": extraction["errors"]})
    if not extraction.get("requirements"):
        return _fail(
            manifest, "extract",
            "no requirements in formal/spec/requirements.md; fill it from "
            "prompts/extract.md, then re-run the pipeline")
    record(manifest, "extract", extra={
        "requirements": len(extraction["requirements"]),
        "features": len(extraction.get("features") or []),
        "unclear": extraction["stats"]["unclear"],
    })

    # Spec-authored SVA is compulsory: every snippet must be a requirement.
    spec_sva_items = extraction.get("spec_sva") or []
    sva_reqs = [q for q in extraction["requirements"] if q.get("spec_sva")]
    missing_sva = []
    for item in spec_sva_items:
        raw = str(item.get("text") or "").strip()
        if raw and not any(str((q.get("spec_sva") or {}).get("text") or "").strip() == raw
                           for q in sva_reqs):
            missing_sva.append(str(item.get("line") or "?"))
    if missing_sva:
        return _fail(
            manifest, "extract",
            "spec contains SVA/assertion text with no compulsory REQ-SVA requirement "
            f"(spec lines: {', '.join(missing_sva)}); re-run extract and approve the "
            "updated requirements",
            {"missing_spec_sva_lines": missing_sva})

    from fv_questions import collect as collect_questions
    questions = collect_questions(manifest, bundle=extraction, contract={})
    if (questions.get("summary") or {}).get("blocking", 0):
        try:
            from fv_handoff import build as build_handoff, write as write_handoff_doc
            from fv_questions import write_questions
            write_questions(manifest, questions)
            write_handoff_doc(manifest, build_handoff(manifest, questions, None, None))
        except Exception:
            pass
        return _fail(
            manifest, "extract",
            f"{questions['summary']['blocking']} blocking clarification question(s) are "
            "open. formal-sva must not answer them: hand formal/reports/handoff.md to the "
            "spec/RTL owner (human engineer or spec/RTL-generation skill) and re-run after "
            "they update the spec or formal/spec/answers.json",
            {"questions": questions.get("artifacts") or {}})

    # Extraction approval is no longer a compulsory gate; generated SVA/properties
    # approval is enforced before run/signoff.

    # -- contract -----------------------------------------------------------------------------
    if not quiet:
        print("pipeline: contract")
    try:
        # Rebuild the bundle from the current extraction and RTL before the
        # validator reads it.  Without this a second run could validate a stale
        # requirement list.
        prepare(manifest, quiet=True)
        validation, _contract, _bundle, _interface = validate_design(
            manifest, Path(contract) if contract else None, strict)
    except FvError as exc:
        return _fail(manifest, "contract", str(exc))
    if not validation.ok:
        messages = [str(e) for e in validation.errors]
        return _fail(manifest, "contract", "contract validation failed",
                     {"errors": messages})
    # Functional-correctness gate: every mandatory feature with clear temporal
    # requirements must be checked by at least one assertion.
    from fv_coverage import contract_gaps
    gaps = contract_gaps(_bundle or {}, _contract or {})
    gap_errors = [g for g in gaps if g.get("severity") == "error"]
    if gap_errors:
        try:
            from fv_handoff import build as build_handoff, write as write_handoff_doc
            write_handoff_doc(manifest, build_handoff(manifest, questions, None, gaps,
                                                      (_bundle or {}).get("domains") or {}))
        except Exception:
            pass
        return _fail(manifest, "contract",
                     "the contract does not check every mandatory feature "
                     "(see formal/reports/handoff.md)",
                     {"errors": [g["message"] for g in gap_errors]})
    record(manifest, "contract", extra={
        "feature_gaps": [g["code"] + ":" + str(g.get("feature")) for g in gaps],
        "warnings": len(validation.warnings),
        "stats": validation.stats,
    })

    # -- structural ---------------------------------------------------------------------------
    try:
        from fv_structural import run as structural_run
        structural = structural_run(manifest)
        if structural.get("overall") not in ("PASS", "WARN"):
            return _fail(manifest, "contract", "structural checks failed",
                         {"structural": structural.get("artifacts")})
    except Exception as exc:
        # Structural checks are best-effort if environment lacks tools.
        pass

    # -- render -------------------------------------------------------------------------------
    if not quiet:
        print("pipeline: render")
    try:
        render(manifest, Path(contract) if contract else None, depth, quiet=True)
    except FvError as exc:
        return _fail(manifest, "render", str(exc))
    record(manifest, "render")

    # Generate SVA catalog for human review (no results required).
    try:
        from fv_catalog import write_catalog
        write_catalog(manifest, results=None)
    except Exception as exc:
        if not quiet:
            print(f"pipeline: warning: catalog generation failed: {exc}")

    # Compulsory human gate: generated SVA/properties must be reviewed before run/signoff.
    if not quiet:
        print("pipeline: sva-approval")
    try:
        approval = check_sva_approval(manifest, strict=True)
    except Exception as exc:
        return _fail(manifest, "render", str(exc), {"human_gate": "sva_approval"})
    record(manifest, "sva_approval", status="ok",
           extra={"reviewer": approval.get("reviewer"), "sva_digest": approval.get("sva_digest")})

    # -- run ----------------------------------------------------------------------------------
    if not quiet:
        print("pipeline: run")
    try:
        results = run_all(
            manifest, Path(contract) if contract else None, depth, timeout_s,
            jobs, induction, quiet=quiet, with_review=False,
            backend_override=backend)
    except BackendUnavailable:
        raise
    except FvError as exc:
        if str(exc).startswith("BACKEND_UNAVAILABLE"):
            raise
        return _fail(manifest, "run", str(exc))
    record(manifest, "run", status="ok" if results["summary"]["overall"] == "PASS" else "failed",
           extra={"summary": results["summary"]})

    # -- waveform snapshots (best-effort, P5) --------------------------------------------------
    try:
        from fv_waveform import generate_for_results
        wave = generate_for_results(manifest)
        results.setdefault("artifacts", {})["waveforms"] = "formal/reports/waveforms/index.json"
        results["waveforms"] = {"generated": wave.get("generated", 0)}
    except Exception as _exc:
        results.setdefault("warnings", []).append(f"waveform snapshot generation failed: {_exc}")

    # -- review -------------------------------------------------------------------------------
    if not quiet:
        print("pipeline: review")
    review_error = ""
    try:
        review_doc = review_results(manifest)
        artifacts = write_review(manifest, review_doc)
        results["review"] = {
            "overall": review_doc["overall"],
            "summary": review_doc["summary"],
            "artifacts": artifacts,
        }
        results["review_findings"] = review_doc.get("findings") or []
        results["artifacts"].update(artifacts)
        from fv_run import write_artifacts
        write_artifacts(manifest, results, allow_review_errors=allow_review_errors)
        review_status = ("failed" if review_doc["overall"] == "ACTION_REQUIRED"
                         else "ok")
        record(manifest, "review", status=review_status,
               extra={"overall": review_doc["overall"],
                      "summary": review_doc["summary"]})
        if review_doc["overall"] == "ACTION_REQUIRED" and not allow_review_errors:
            review_error = ("SVA/constraint review found blocking issues; inspect "
                            "formal/reports/sva_review.md")
    except FvError as exc:
        return _fail(manifest, "review", str(exc))

    # -- regress ------------------------------------------------------------------------------
    regress_doc: dict[str, Any] | None = None
    regress_error = ""
    if no_regress:
        record(manifest, "regress", status="skipped", extra={"reason": "--no-regress"})
    else:
        if not quiet:
            print("pipeline: regress")
        from fv_regress import regress_design

        bpath = baseline
        has_baseline = bool(bpath) or (
            project_root(manifest) / "formal" / "regression" / "baseline.json").is_file()
        if not has_baseline and not update_baseline:
            return _fail(
                manifest, "regress",
                "no baseline yet; run with --update-baseline to create it after "
                "reviewing the results")
        if update_baseline and review_error:
            return _fail(
                manifest, "regress",
                "refusing to update the regression baseline while the SVA/constraint "
                "review requires action; fix the findings or pass "
                "--allow-review-errors for an explicit exception")
        try:
            regress_doc = regress_design(
                manifest, bpath, None, contract,
                update=update_baseline, force=force, run=False, quiet=quiet,
                allow_review_errors=allow_review_errors)
        except FvError as exc:
            return _fail(manifest, "regress", str(exc))
        record(manifest, "regress",
               status="ok" if regress_doc.get("overall") in ("PASS", "WARN") else "failed",
               extra={"overall": regress_doc.get("overall")})

    if regress_doc is not None:
        results["regression"] = {
            "overall": regress_doc.get("overall"),
            "summary": regress_doc.get("summary"),
            "artifacts": regress_doc.get("artifacts"),
        }
    from fv_run import compute_signoff, write_artifacts

    results["signoff"] = compute_signoff(results, manifest, regress_doc,
                                         allow_review_errors=allow_review_errors)
    write_artifacts(manifest, results, allow_review_errors=allow_review_errors)

    verification = results["summary"]["overall"]
    overall = "PASS"
    if verification != "PASS" or review_error:
        overall = "FAIL"
    if regress_doc is not None and regress_doc.get("overall") not in ("PASS", "WARN"):
        overall = "FAIL"
    if not results.get("signoff", {}).get("signoff_ready", True):
        # Signoff is stricter than verification pass/fail; do not mask it.
        if verification == "PASS" and not review_error and (
                regress_doc is None or regress_doc.get("overall") in ("PASS", "WARN")):
            overall = "FAIL"
    return {
        "overall": overall,
        "verification": verification,
        "review": (results.get("review") or {}).get("overall"),
        "regression": (regress_doc or {}).get("overall"),
        "review_error": review_error,
        "summary": results["summary"],
        "results": results,
        "regression_doc": regress_doc,
        "steps": status(manifest),
    }
