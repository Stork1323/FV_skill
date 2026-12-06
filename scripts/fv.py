#!/usr/bin/env python3
"""Command-line entry point of the formal-sva skill.

Only the extraction and contract-writing steps need an LLM.  Everything else --
parsing, validation, rendering, proving, review, reporting and regression -- is
deterministic and available here.

Ordered flow:

  fv.py all        extract -> contract -> render -> run -> review -> regress

Building blocks (each records its pipeline step):

  fv.py init       create formal/design.json for a project
  fv.py extract    spec.md -> requirements.md -> requirements.json
  fv.py prepare    build the contract-writing bundle
  fv.py validate   validate formal_contract.json and its traceability
  fv.py render     render standard SVA and backend monitors
  fv.py run        run every property, write results and reports
  fv.py review     review SVA and constraints for vacuity/coverage issues
  fv.py report     rebuild report.md/report.json/JUnit from existing results
  fv.py regress    compare against the committed baseline
  fv.py questions  rebuild the clarification report
  fv.py rules      generate the project rule files
  fv.py tools      show or validate the tool configuration
  fv.py status     show the recorded pipeline state
  fv.py doctor     check the local toolchain and backend availability

Exit codes: 0 success, 1 verification failure or regression, 2 usage/setup error.
"""

from __future__ import annotations

import argparse
import json
import shlex
import shutil
import sys
from pathlib import Path
from typing import Any

# Make sibling modules importable when invoked as a script or as `python -m`.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from fv_common import (  # noqa: E402
    FvError,
    SKILL_VERSION,
    eprint,
    load_manifest,
    project_root,
    read_json,
    write_json,
    rel_to,
    which_yosys,
    yosys_version,
)


def _cmd_init(args: argparse.Namespace) -> int:
    from fv_bundle import init_design

    # No project/output directory given: everything goes to the current directory.
    project = Path(args.project).expanduser() if args.project else Path.cwd()
    path = init_design(project, args.top, args.clock, args.reset,
                       args.force, spec=args.spec, rtl=args.rtl,
                       sources=args.source or None,
                       legacy_extraction=args.legacy_extraction,
                       output_dir=args.out_dir, frontend=args.frontend,
                       defines=args.define or None,
                       allow_blackboxes=args.allow_blackboxes)
    if not args.project:
        print(f"project directory: {project} (current directory; pass --project to change)")
    manifest = load_manifest(path)
    if not args.legacy_extraction:
        from fv_analysis import analysis_path, scaffold
        if not analysis_path(manifest).is_file() or args.force:
            try:
                apath = scaffold(manifest, force=args.force)
                print(f"spec analysis scaffold: {apath}")
                print("  spec points and RTL module candidates: formal/spec/spec_points.md")
            except FvError as exc:
                print(f"warning: could not scaffold the spec analysis: {exc}")
        print("next: fill formal/spec/spec_analysis.json using prompts/analyze.md, then run")
        print(f"  python3 scripts/fv.py analyze --design {path}")
        return 0
    if args.no_prepare:
        return 0
    extraction_path = Path(manifest["_paths"]["extraction"])
    extraction = read_json(extraction_path) if extraction_path.is_file() else {}
    if not extraction.get("requirements"):
        print("prepare skipped: formal/spec/requirements.md has no requirements yet.")
        print("next: read prompts/extract.md, fill the requirement sections, then run")
        print(f"  python3 scripts/fv.py prepare --design {path}")
        return 0
    return _prepare_path(path, args.out, quiet=False)


def _prepare_path(design: str | Path, out: str | None = None, quiet: bool = False) -> int:
    from fv_bundle import prepare

    manifest = load_manifest(design)
    prepare(manifest, Path(out) if out else None, quiet=quiet)
    return 0


def _cmd_mutate(args: argparse.Namespace) -> int:
    from fv_analysis import analyze, is_analysis_project
    from fv_mutate import mutate
    manifest = load_manifest(args.design)
    if not is_analysis_project(manifest):
        print("error: `mutate` works on the spec-analysis flow (formal/spec/spec_analysis.json)",
              file=sys.stderr)
        return 2
    doc = mutate(manifest, args.target or None, args.max_mutants, args.timeout, args.quiet)
    analyze(manifest, quiet=True)       # refresh summary.md with the kill rate
    s = doc.get("summary") or {}
    print(f"mutation: {s.get('killed', 0)}/{s.get('valid', 0)} killed"
          + (f" ({s['kill_rate']}%)" if s.get("kill_rate") is not None else "")
          + "  report: formal/reports/mutation.md")
    return 0


def _cmd_prepare(args: argparse.Namespace) -> int:
    from fv_analysis import is_analysis_project
    if is_analysis_project(load_manifest(args.design)):
        print("error: `prepare` belongs to the legacy requirements.md flow. In the spec-analysis flow "
              "use `fv.py analyze --design D --refresh-inventory` to re-read the spec and RTL.",
              file=sys.stderr)
        return 2
    return _prepare_path(args.design, args.out, args.quiet)


def _cmd_approve_extraction(args: argparse.Namespace) -> int:
    """Legacy: record human acceptance of extracted requirements.

    Extraction approval is no longer a compulsory gate. Prefer `approve-sva` for
    the required generated SVA/properties review.
    """
    from fv_pipeline import record, extraction_digest
    from fv_common import sha256_file

    manifest = load_manifest(args.design)
    paths = {k: Path(v) for k, v in manifest["_paths"].items()}
    req_path = paths["extraction"]
    if not req_path.is_file():
        print("error: formal/spec/requirements.json not found; run extract first", file=sys.stderr)
        return 1
    if not str(args.reviewer or "").strip():
        print("error: --reviewer is required (human who accepted the extraction)", file=sys.stderr)
        return 1
    req = read_json(req_path)
    stats = req.get("stats") or {}
    approval = {
        "schema_version": "1.0",
        "approved": True,
        "reviewer": str(args.reviewer).strip(),
        "reviewed_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "requirements_sha256": extraction_digest(req_path),
        "requirements_md_sha256": sha256_file(paths["requirements"]) if paths["requirements"].is_file() else "",
        "spec_sha256": str((req.get("design") or {}).get("spec_sha256") or ""),
        "spec_sva_sha256": sha256_file(req_path.parent / "spec_sva.json") if (req_path.parent / "spec_sva.json").is_file() else "",
        "stats": stats,
        "note": str(args.note or ""),
        "legacy": True,
    }
    out = paths["extraction"].parent / "extraction_approval.json"
    write_json(out, approval)
    record(manifest, "extract_approval", status="ok", extra={"reviewer": approval["reviewer"], "requirements_sha256": approval["requirements_sha256"]})
    if not args.quiet:
        print(f"extraction approved by {approval['reviewer']} (legacy; not required)")
        print(f"  {out}")
        print(f"  requirements_sha256: {approval['requirements_sha256']}")
    return 0


def _confirm_digest(args: argparse.Namespace, digest: str, info: list[tuple[str, str]]) -> str | None:
    """Ask the human reviewer to confirm the digest they reviewed.

    Returns how it was confirmed ("flag" or "tty"), or None (message printed).
    Order: --confirm; an interactive prompt on stdin or, when stdin is not a
    terminal (IDE run buttons, pipes), on the controlling terminal /dev/tty;
    otherwise print the digest and the exact command to finish the approval.
    """
    expected = digest[:12]
    if args.confirm:
        if args.confirm.strip() != expected:
            print(f"error: --confirm {args.confirm.strip()!r} does not match the current digest "
                  f"prefix {expected!r}; the SVA changed after review or the wrong digest was copied. "
                  "Re-read the catalog, then confirm the current digest.", file=sys.stderr)
            return None
        return "flag"
    prompt = "Type the first 12 characters of the digest to approve: "
    lines = [f"{k:<12}: {v}" for k, v in info] + [f"{'digest':<12}: {digest}"]
    if sys.stdin.isatty():
        print("\n".join(lines))
        try:
            typed = input(prompt).strip()
        except EOFError:
            typed = ""
        if typed != expected:
            print("error: digest prefix does not match; not approved", file=sys.stderr)
            return None
        return "tty"
    try:
        with open("/dev/tty", "r+", encoding="utf-8") as tty:
            tty.write("\n".join(lines) + "\n" + prompt)
            tty.flush()
            typed = tty.readline().strip()
        if typed != expected:
            print("error: digest prefix does not match; not approved", file=sys.stderr)
            return None
        return "tty"
    except OSError:
        pass
    cmd = ["python3", str(Path(__file__).resolve()), "approve-sva", "--design", shlex.quote(str(args.design)),
           "--reviewer", shlex.quote(str(args.reviewer)), "--confirm", expected]
    if args.note:
        cmd += ["--note", shlex.quote(str(args.note))]
    print("\n".join(lines), file=sys.stderr)
    print("No interactive terminal is available to type the digest. After reviewing the catalog, "
          "confirm the digest above by re-running:", file=sys.stderr)
    print("  " + " ".join(cmd), file=sys.stderr)
    return None


def _approve_analysis(args: argparse.Namespace, manifest: dict[str, Any]) -> int:
    """Human approval of the project SVA catalog (all verification targets)."""
    from fv_analysis import approve, project_digest
    catalog_md = Path(manifest["_paths"]["reports"]) / "sva_catalog.md"
    dig = project_digest(manifest)
    if args.print_digest:
        print(dig["digest"])
        return 0
    reviewer = str(args.reviewer or "").strip()
    if not reviewer:
        print("error: --reviewer is required", file=sys.stderr)
        return 1
    if any(m in reviewer.lower() for m in AGENT_REVIEWER_MARKERS):
        print(f"error: reviewer {reviewer!r} looks like an AI agent; the SVA approval is a human gate",
              file=sys.stderr)
        return 1
    if not catalog_md.is_file():
        print("error: formal/reports/sva_catalog.md is missing; run `fv.py analyze` first", file=sys.stderr)
        return 1
    via = _confirm_digest(args, dig["digest"], [("SVA catalog", str(catalog_md)),
                                                ("targets", ", ".join(dig["targets"]))])
    if via is None:
        return 1
    out = approve(manifest, reviewer, via, str(args.note or ""))
    if not args.quiet:
        print(f"SVA catalog approved by {reviewer} for {len(dig['targets'])} target(s)")
        print(f"  {out}")
    return 0


AGENT_REVIEWER_MARKERS = ("claude", "agent", "formal-sva", "formal_sva", "llm", "gpt", "bot", "assistant")


def _cmd_approve_sva(args: argparse.Namespace) -> int:
    """Compulsory human gate: record human acceptance of generated SVA/properties.

    The approval binds the reviewer to the exact digest of the contract and the
    rendered SVA.  The reviewer must see that digest: interactively by typing
    its first 12 characters, or non-interactively with ``--confirm <digest12>``.
    An AI agent must never run this command (see SKILL.md, "Human gates").
    """
    from fv_pipeline import record, sva_digest

    manifest = load_manifest(args.design)
    from fv_analysis import is_analysis_project
    if is_analysis_project(manifest):
        return _approve_analysis(args, manifest)
    paths = {k: Path(v) for k, v in manifest["_paths"].items()}
    contract_path = paths["contract"]
    manifest_path = Path(paths["sva"]) / "generated" / "fv_manifest.json"
    catalog_md = Path(paths["reports"]) / "sva_catalog.md"
    dig = sva_digest(manifest)
    if args.print_digest:
        print(dig["digest"])
        return 0

    reviewer = str(args.reviewer or "").strip()
    if not reviewer:
        print("error: --reviewer is required (human who reviewed generated SVA/properties)", file=sys.stderr)
        return 1
    if any(m in reviewer.lower() for m in AGENT_REVIEWER_MARKERS):
        print(f"error: reviewer {reviewer!r} looks like an AI agent; the SVA approval is a "
              "human gate", file=sys.stderr)
        return 1
    # The reviewer must have been able to read the catalog for the current SVA.
    if not catalog_md.is_file() or (manifest_path.is_file()
                                    and catalog_md.stat().st_mtime < manifest_path.stat().st_mtime):
        print("error: formal/reports/sva_catalog.md is missing or older than the rendered SVA; "
              "run `fv.py catalog --design ...`, review it, then approve", file=sys.stderr)
        return 1

    via = _confirm_digest(args, dig["digest"], [("SVA catalog", str(catalog_md)),
                                                ("contract", str(contract_path))])
    if via is None:
        return 1

    approval = {
        "schema_version": "1.1",
        "approved": True,
        "reviewer": reviewer,
        "reviewed_at": __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
        "approved_via": via,
        "sva_digest": dig["digest"],
        "contract_sha256": dig["contract_sha256"],
        "manifest_sha256": dig["manifest_sha256"],
        "catalog_json_sha256": dig.get("catalog_json_sha256", ""),
        "catalog_md_sha256": dig.get("catalog_md_sha256", ""),
        "generated_files": int(dig.get("generated_files") or 0),
        "contract_path": rel_to(project_root(manifest), contract_path) if contract_path.is_file() else str(contract_path),
        "manifest_path": rel_to(project_root(manifest), manifest_path) if manifest_path.is_file() else str(manifest_path),
        "note": str(args.note or ""),
    }
    out = Path(paths.get("spec_dir", Path(paths["extraction"]).parent)) / "sva_approval.json"
    write_json(out, approval)
    record(manifest, "sva_approval", status="ok", extra={
        "reviewer": approval["reviewer"], "sva_digest": approval["sva_digest"]})
    if not args.quiet:
        print(f"SVA/properties approved by {approval['reviewer']}")
        print(f"  {out}")
        print(f"  sva_digest: {approval['sva_digest']}")
    return 0


def _cmd_extract(args: argparse.Namespace) -> int:
    from fv_extract import extract, update_spec_hash, write_extraction_artifacts
    from fv_pipeline import record
    from fv_questions import collect

    manifest = load_manifest(args.design)
    if args.update_spec_hash:
        refresh = update_spec_hash(manifest)
        if not args.quiet:
            state = "unchanged" if not refresh["changed"] else "updated"
            print(f"spec_sha256: {state} ({refresh['spec_sha256']})")
    doc = extract(manifest, force=args.force, quiet=args.quiet)
    write_extraction_artifacts(manifest, doc)
    questions = collect(manifest, bundle=doc, contract={})
    record(manifest, "extract", status="ok" if doc["stats"]["ready"] else "failed",
           extra={"stats": doc["stats"],
                  "blocking_questions": questions["summary"]["blocking"]})
    if not doc["stats"]["ready"]:
        return 1
    return 0 if questions["summary"]["blocking"] == 0 else 1


def _cmd_validate(args: argparse.Namespace) -> int:
    from fv_contract import validate_design
    from fv_pipeline import record

    manifest = load_manifest(args.design)
    validation, _contract, _bundle, _interface = validate_design(
        manifest, Path(args.contract) if args.contract else None, args.strict)
    record(manifest, "contract", status="ok" if validation.ok else "failed",
           extra={"errors": len(validation.errors),
                  "warnings": len(validation.warnings),
                  "stats": validation.stats})
    if args.json:
        print(json.dumps({
            "ok": validation.ok,
            "errors": [str(e) for e in validation.errors],
            "warnings": [str(w) for w in validation.warnings],
            "stats": validation.stats,
        }, indent=2))
    else:
        for error in validation.errors:
            print(f"ERROR {error}")
        for warning in validation.warnings:
            print(f"WARN  {warning}")
        print(json.dumps(validation.stats, indent=2))
    return 0 if validation.ok else 1


def _cmd_render(args: argparse.Namespace) -> int:
    from fv_pipeline import record
    from fv_render import render

    manifest = load_manifest(args.design)
    render(manifest, Path(args.contract) if args.contract else None, args.depth,
           quiet=args.quiet)
    record(manifest, "render")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    from fv_pipeline import check_sva_approval, record
    from fv_run import run_all

    manifest = load_manifest(args.design)
    check_sva_approval(manifest)
    results = run_all(
        manifest,
        Path(args.contract) if args.contract else None,
        args.depth,
        args.timeout,
        args.jobs,
        False if args.no_induction else None,
        args.property or None,
        quiet=args.quiet,
        render_if_stale=not args.no_render,
        with_review=not args.no_review,
        backend_override=args.backend,
    )
    record(manifest, "run",
           status="ok" if results["summary"]["overall"] == "PASS" else "failed",
           extra={"summary": results["summary"]})
    if results.get("review"):
        record(manifest, "review",
               status="ok" if results["review"]["overall"] != "ACTION_REQUIRED" else "failed",
               extra={"overall": results["review"]["overall"]})
    return 0 if results["summary"]["overall"] == "PASS" else 1



def _cmd_structural(args: argparse.Namespace) -> int:
    from fv_structural import run as structural_run
    manifest = load_manifest(args.design)
    res = structural_run(manifest)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"structural: {res.get('overall')}")
        for c in res.get('checks') or []:
            print(f"  [{c.get('status')}] {c.get('id')}: {c.get('message')}")
    return 0 if res.get('overall') == 'PASS' else 1
def _cmd_review(args: argparse.Namespace) -> int:
    from fv_pipeline import record
    from fv_review import review, write_review

    manifest = load_manifest(args.design)
    results = read_json(Path(args.results)) if args.results else None
    doc = review(manifest, results,
                 Path(args.contract) if args.contract else None)
    write_review(manifest, doc)
    record(manifest, "review",
           status="ok" if doc["overall"] != "ACTION_REQUIRED" else "failed",
           extra={"overall": doc["overall"], "summary": doc["summary"]})
    root = project_root(manifest)
    print(f"review: {rel_to(root, Path(manifest['_paths']['reports']) / 'sva_review.md')}")
    print(f"overall: {doc['overall']}  "
          + "  ".join(f"{k}={v}" for k, v in sorted((doc.get('summary') or {}).items())
                      if isinstance(v, int)))
    return 0 if doc["overall"] != "ACTION_REQUIRED" else 1





def _cmd_waveforms(args: argparse.Namespace) -> int:
    from fv_waveform import generate_for_results
    from fv_run import _merge_waveform_artifacts, write_artifacts
    manifest = load_manifest(args.design)
    results_path = Path(manifest["_paths"]["results"])
    results = read_json(results_path) if results_path.is_file() else None
    res = generate_for_results(manifest, results)
    if results is not None:
        _merge_waveform_artifacts(manifest, results, res, project_root(manifest))
        try:
            from fv_catalog import write_catalog
            results.setdefault("artifacts", {}).update(write_catalog(manifest, results))
        except Exception:
            pass
        write_json(results_path, results)
        write_artifacts(manifest, results)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"waveforms: {res.get('generated',0)} generated")
        for a in res.get('artifacts',[])[:20]:
            print(f"  {a.get('property')}: vcd={a.get('vcd')} svg={a.get('svg')} gtkw={a.get('gtkw')}")
    return 0


def _cmd_catalog(args: argparse.Namespace) -> int:
    from fv_catalog import write_catalog
    manifest = load_manifest(args.design)
    results_path = Path(manifest["_paths"]["results"])
    results = read_json(results_path) if results_path.is_file() else None
    arts = write_catalog(manifest, results)
    if args.json:
        print(json.dumps(arts, indent=2))
    else:
        print(f"catalog: {arts.get('catalog_md')}")
        print(f"catalog: {arts.get('catalog_json')}")
    return 0
def _cmd_matrix(args: argparse.Namespace) -> int:
    from fv_matrix import report
    manifest = load_manifest(args.design)
    res = report(manifest)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"config_matrix: {res.get('overall')}  declared={res.get('declared_configurations')}")
    return 0 if res.get('overall') in ('PASS','NO_CONFIGS') else 1
def _cmd_replay(args: argparse.Namespace) -> int:
    from fv_replay import replay_property

    manifest = load_manifest(args.design)
    res = replay_property(manifest, args.property, timeout_s=args.timeout)
    if args.json:
        print(json.dumps(res, indent=2))
    else:
        print(f"replay: {res.get('status')}  property={res.get('id')}")
        if res.get('reason'):
            print(f"reason: {res['reason']}")
        if res.get('output'):
            print(res['output'][-1000:])
    return 0 if res.get('status') in ('REPLAYED_FAIL', 'SKIPPED') else 1
def _cmd_report(args: argparse.Namespace) -> int:
    from fv_run import check_results_binding, write_artifacts

    manifest = load_manifest(args.design)
    path = Path(args.results) if args.results else Path(manifest["_paths"]["results"])
    if not path.is_file():
        raise FvError(f"results not found: {path}\nrun `fv.py run --design ...` first")
    results = read_json(path)
    binding_errors = check_results_binding(results, manifest)
    if binding_errors and not args.allow_stale:
        raise FvError("stale or incomplete results:\n" + "\n".join(f"  {e}" for e in binding_errors))
    if binding_errors:
        eprint("warning: stale or incomplete results:\n" + "\n".join(f"  {e}" for e in binding_errors))
    write_artifacts(manifest, results)
    root = project_root(manifest)
    reports = Path(manifest["_paths"]["reports"])
    print(f"report: {rel_to(root, reports / 'report.md')}")
    print(f"junit:  {rel_to(root, reports / 'junit.xml')}")
    print(f"overall: {(results.get('summary') or {}).get('overall')}")
    return 0 if (results.get("summary") or {}).get("overall") == "PASS" else 1


def _cmd_regress(args: argparse.Namespace) -> int:
    from fv_pipeline import check_sva_approval, record
    from fv_regress import regress_design, regress_suite

    if args.suite:
        result = regress_suite(args.suite, args.update, args.force, args.run,
                               args.allow_review_errors, args.quiet, args.out)
        return 0 if result.get("overall") in ("PASS", "WARN") else 1
    if not args.design:
        raise FvError("pass --design or --suite")
    manifest = load_manifest(args.design)
    if args.update:
        check_sva_approval(manifest, strict=True)
    result = regress_design(
        manifest,
        args.baseline,
        args.results,
        args.contract,
        args.update,
        args.force,
        args.allow_review_errors,
        args.run,
        args.depth,
        args.timeout,
        args.jobs,
        quiet=args.quiet,
        backend_override=getattr(args, "backend", None),
    )
    record(manifest, "regress",
           status="ok" if result.get("overall") in ("PASS", "WARN") else "failed",
           extra={"overall": result.get("overall")})
    return 0 if result.get("overall") in ("PASS", "WARN") else 1


def _cmd_questions(args: argparse.Namespace) -> int:
    from fv_questions import collect, write_questions

    manifest = load_manifest(args.design)
    doc = collect(manifest)
    write_questions(manifest, doc)
    root = project_root(manifest)
    print(f"questions: {rel_to(root, Path(manifest['_paths']['reports']) / 'questions.md')}")
    print(f"open: {(doc.get('summary') or {}).get('open', 0)}  "
          f"blocking: {(doc.get('summary') or {}).get('blocking', 0)}")
    return 0 if doc.get("summary", {}).get("blocking", 0) == 0 else 1


def _cmd_rules(args: argparse.Namespace) -> int:
    from fv_pipeline import record
    from fv_rules import check, generate

    manifest = load_manifest(args.design)
    if args.check:
        errors = check(manifest)
        for error in errors:
            print(f"ERROR {error}")
        return 1 if errors else 0
    doc = generate(manifest, force=args.force, quiet=args.quiet)
    record(manifest, "rules", extra={"rules_sha256": doc.get("rules_sha256"),
                                     "files": len(doc.get("files") or {})})
    root = project_root(manifest)
    where = (rel_to(root, Path(manifest['_paths']['rules'])) if doc.get("materialized", True)
             else f"{doc.get('location')} (skill rules, not copied: formal.artifacts=concise)")
    print(f"rules: {where}")
    print(f"rules_sha256: {doc.get('rules_sha256')}")
    return 0


def _cmd_tools(args: argparse.Namespace) -> int:
    from fv_tools import (
        backend_config,
        backend_name,
        describe,
        ensure_tools,
        load_tools,
        tools_path,
        validate_tools,
    )

    manifest = load_manifest(args.design)
    ensure_tools(manifest, force=args.reset)
    tools = load_tools(manifest, create=False)
    errors = validate_tools(tools, tools_path(manifest))
    if args.list or args.json:
        rows = [describe(manifest, tools, name) for name in tools.get("backends") or {}]
        if args.json:
            print(json.dumps({"default": tools.get("default"),
                              "errors": errors, "backends": rows}, indent=2))
        else:
            print(f"default: {tools.get('default')}")
            for row in rows:
                state = "available" if row["available"] else "unavailable"
                print(f"  {row['name']:<12} {state:<12} {row.get('description') or ''}")
        return 0 if not errors else 1
    name = backend_name(manifest, tools, args.backend)
    cfg = backend_config(tools, name)
    print(json.dumps({"name": name, "config": cfg, "errors": errors}, indent=2))
    return 0 if not errors else 1


def _cmd_status(args: argparse.Namespace) -> int:
    from fv_pipeline import markdown, summary

    manifest = load_manifest(args.design)
    doc = summary(manifest)
    if args.json:
        print(json.dumps(doc, indent=2))
    else:
        print(markdown(manifest))
    return 0 if doc["overall"] == "CURRENT" else 1


def _cmd_all(args: argparse.Namespace) -> int:
    from fv_pipeline import run as run_pipeline

    manifest = load_manifest(args.design)
    from fv_analysis import is_analysis_project
    if is_analysis_project(manifest):
        from fv_analysis import run_all_targets
        from fv_tools import backend_name, ensure_runnable, load_tools
        tools = load_tools(manifest)
        ensure_runnable(manifest, tools, backend_name(manifest, tools, args.backend))
        doc = run_all_targets(manifest, backend=args.backend, jobs=args.jobs, quiet=args.quiet,
                              update_baseline=bool(getattr(args, "update_baseline", False)),
                              regress=not getattr(args, "no_regress", False))
        for t in doc.get("targets") or []:
            r = t.get("run") or {}
            reg = (r.get("regression") or {}).get("overall")
            print(f"target {t['id']:<16} {r.get('overall', '-'):<5} {r.get('statuses') or t.get('errors') or ''}"
                  + (f"  regression={reg}" if reg else ""))
        a = doc.get("artifacts") or {}
        if a:
            if a.get("summary_md"):
                print(f"report: {a['summary_md']}  (start here)")
            print(f"report: {a.get('formalizability_md')}")
            print(f"report: {a.get('sva_catalog_md')}")
            if a.get("handoff_md"):
                print(f"report: {a['handoff_md']}")
        print(f"pipeline: {doc['overall']}")
        return 0 if doc["overall"] == "PASS" else 1
    result = run_pipeline(
        manifest,
        contract=args.contract,
        depth=args.depth,
        timeout_s=args.timeout,
        jobs=args.jobs,
        induction=False if args.no_induction else None,
        baseline=args.baseline,
        update_baseline=args.update_baseline,
        no_regress=args.no_regress,
        force=args.force,
        strict=args.strict,
        allow_review_errors=args.allow_review_errors,

        quiet=args.quiet,
        backend=args.backend,
    )
    if result["overall"] == "FAIL":
        if result.get("error"):
            eprint(f"error: {result['error']}")
        if result.get("review_error"):
            eprint(f"error: {result['review_error']}")
        return 1
    summary_doc = result.get("summary") or {}
    print(f"pipeline: PASS  verification={result.get('verification')} "
          f"review={result.get('review')} regression={result.get('regression')}")
    return 0


def _cmd_pipeline(args: argparse.Namespace) -> int:
    return _cmd_all(args)


def _cmd_analyze(args: argparse.Namespace) -> int:
    """Validate the spec analysis, build one engine project per target, write the reports."""
    from fv_analysis import analyze, scaffold

    manifest = load_manifest(args.design)
    if getattr(args, "refresh_inventory", False):
        from fv_analysis import write_inventory
        inv, mods = write_inventory(manifest)
        print(f"refreshed formal/spec/spec_points.md ({len(inv)} spec points) and "
              f"formal/spec/rtl_modules.json ({len(mods)} modules); spec_analysis.json unchanged")
        return 0
    if args.scaffold:
        path = scaffold(manifest, force=args.force)
        print(f"wrote {path}")
        print("  spec points and RTL module candidates: formal/spec/spec_points.md")
        return 0
    if args.run:
        from fv_tools import ensure_runnable, load_tools, backend_name
        tools = load_tools(manifest)
        ensure_runnable(manifest, tools, backend_name(manifest, tools, args.backend))
    doc = analyze(manifest, quiet=args.quiet, build=not args.no_build, run=args.run,
                  backend=args.backend, jobs=args.jobs, only=args.target or None,
                  properties=args.property or None)
    if args.json:
        print(json.dumps(doc, indent=2, default=str))
    else:
        for e in doc["errors"]:
            print(f"ERROR {e['code']} {e['where']}: {e['message']}")
        if not args.quiet:
            shown = [w for w in doc["warnings"] if w["code"] != "INVENTORY_NORMATIVE"]
            for w in shown:
                print(f"WARN  {w['code']} {w['where']}: {w['message']}")
            n = sum(1 for w in doc["warnings"] if w["code"] == "INVENTORY_NORMATIVE")
            if n:
                print(f"WARN  {n} normative statement(s) are not cited by any item "
                      "(listed in the formalizability report)")
        for t in doc["targets"]:
            state = ("ERROR" + (" (not run)" if args.run else "")) if t.get("errors") else "ok"
            run = t.get("run") or {}
            extra = (f"  run={run.get('overall')} {run.get('statuses')}" if run else "")
            print(f"target {t['id']:<16} {t.get('module', ''):<32} {t.get('properties', 0):>3} properties  {state}{extra}")
            for e in t.get("errors") or []:
                print(f"  ERROR {e}")
        a = doc["artifacts"]
        if a.get("summary_md"):
            print(f"report: {a['summary_md']}  (start here)")
        print(f"report: {a['formalizability_md']}")
        print(f"report: {a['sva_catalog_md']}")
        if a.get("handoff_md"):
            print(f"report: {a['handoff_md']}")
    return 0 if doc["ok"] else 1


def _cmd_handoff(args: argparse.Namespace) -> int:
    """Rebuild the handoff report (questions, feature gaps, results needing an owner)."""
    from fv_run import write_handoff

    manifest = load_manifest(args.design)
    results_path = Path(manifest["_paths"]["results"])
    results = read_json(results_path) if results_path.is_file() else None
    doc = write_handoff(manifest, results)
    if results is not None:
        write_json(results_path, results)
    s = doc["summary"]
    print(f"handoff: {doc['status']}  items={s['items']} blocking={s['blocking']} "
          f"by_group={s['by_group']}")
    print(f"  {doc['artifacts']['handoff_md']}")
    return 0 if doc["status"] == "CLEAR" else 1


def _cmd_doctor(args: argparse.Namespace) -> int:
    from fv_tools import describe, load_tools, tools_path

    from fv_tools import executable as tool_executable, frontend_config, frontend_name

    ok = True
    print(f"formal-sva {SKILL_VERSION}")
    print(f"python      {sys.version.split()[0]}")
    fe_manifest: dict = {}
    if args.design:
        try:
            fe_manifest = load_manifest(args.design)
        except FvError:
            fe_manifest = {}
    frontend = frontend_name(fe_manifest)
    q3 = tool_executable(frontend_config(fe_manifest))
    print(f"q3aformal   {q3 or 'MISSING'}")
    try:
        yosys = which_yosys()
        print(f"yosys       {yosys}")
        print(f"            {yosys_version()}")
    except FvError as exc:
        need = frontend == "yosys"
        ok = ok and not need
        print(f"yosys       {'MISSING (' + str(exc) + ')' if need else 'not found (optional: frontend/backend yosys, symbiyosys)'}")
    fe_ok = bool(q3) if frontend == "q3aformal" else shutil.which("yosys") is not None
    print(f"frontend    {frontend} ({'available' if fe_ok else 'UNAVAILABLE'}; reads the RTL: interface, "
          "modules, clock/reset/CDC)")
    if not fe_ok:
        ok = False
        if frontend == "q3aformal":
            print("            install Q3AFORMAL, or set formal.frontend to \"yosys\" in design.json "
                  "(ask the user which)")
    verilator = shutil.which("verilator")
    print(f"verilator   {verilator or 'not found (optional, lint only)'}")
    print(f"sby         {shutil.which('sby') or 'not found (only needed for --backend symbiyosys)'}")
    if args.design:
        try:
            manifest = load_manifest(args.design)
            print(f"design      {manifest['_path']}")
            print(f"root        {manifest['_root']}")
            print(f"contract    {manifest['_paths']['contract']}")
            print(f"results     {manifest['_paths']['results']}")
            tools = load_tools(manifest)
            print(f"tools       {tools_path(manifest)}")
            for name in tools.get("backends") or {}:
                row = describe(manifest, tools, name)
                state = "available" if row["available"] else "unavailable"
                print(f"  backend   {name:<12} {state:<12} {row.get('description') or ''}")
            from fv_tools import backend_decision, backend_name, format_decision
            selected = backend_name(manifest, tools, getattr(args, "backend", None))
            sel_row = describe(manifest, tools, selected)
            print(f"selected    {selected} ({'available' if sel_row['available'] else 'UNAVAILABLE'})")
            if not sel_row["available"]:
                ok = False
                print(format_decision(backend_decision(manifest, tools, selected)))
            from fv_pipeline import summary

            state = summary(manifest)
            print(f"pipeline    {state['overall']}")
            for step in state["steps"]:
                print(f"  {step['step']:<9} {step['status']:<8} {step['reason']}")
        except FvError as exc:
            ok = False
            print(f"design      ERROR ({exc})")
    return 0 if ok else 1


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="fv.py",
        description="spec-traceable formal SVA generation and verification",
    )
    ap.add_argument("--version", action="version", version=f"formal-sva {SKILL_VERSION}")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="create formal/design.json for a project")
    p.add_argument("--project", help="project directory for formal/design.json (default: current directory)")
    p.add_argument("--out-dir", help="directory for generated outputs (default: the project directory)")
    p.add_argument("--top")
    p.add_argument("--clock")
    p.add_argument("--reset")
    p.add_argument("--spec", help="spec.md or the directory that contains it")
    p.add_argument("--rtl", help="RTL file, file list or directory")
    p.add_argument("--source", action="append", default=[], help="extra RTL source (repeatable)")
    p.add_argument("--allow-blackboxes", action="store_true",
                   help="continue when the RTL instantiates modules with no RTL (default: stop, exit 4)")
    p.add_argument("--define", action="append", default=[],
                   help="preprocessor macro for the RTL, NAME or NAME=VALUE (repeatable), "
                        "e.g. the macro that selects the synthesizable view")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-prepare", action="store_true")
    p.add_argument("--legacy-extraction", action="store_true",
                   help="use the old requirements.md extraction flow instead of the spec analysis")
    p.add_argument("--frontend", choices=["q3aformal", "yosys"],
                   help="tool that reads the RTL (default: q3aformal, from formal/tools.json)")
    p.add_argument("--out")
    p.set_defaults(func=_cmd_init)

    p = sub.add_parser("extract", help="parse spec.md into requirement extraction")
    p.add_argument("--design", required=True)
    p.add_argument("--force", action="store_true",
                   help="regenerate requirements.md from structured_spec or scaffold")
    p.add_argument("--update-spec-hash", action="store_true",
                   help="after reviewing the extraction against a changed spec, "
                        "record the current spec hash")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_extract)

    p = sub.add_parser("approve-extraction", help="Legacy: record human acceptance of extracted requirements (not required)")
    p.add_argument("--design", required=True)
    p.add_argument("--reviewer", required=True, help="Human reviewer name/id who accepted the extraction")
    p.add_argument("--note", default="", help="Optional review note")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_approve_extraction)

    p = sub.add_parser("approve-sva", help="COMPULSORY human gate: record human acceptance of generated SVA/properties")
    p.add_argument("--design", required=True)
    p.add_argument("--reviewer", help="Human reviewer name/id who reviewed generated SVA/properties")
    p.add_argument("--confirm", help="first 12 characters of the sva_digest the human reviewed (non-interactive)")
    p.add_argument("--print-digest", action="store_true", help="print the current sva_digest and exit")
    p.add_argument("--note", default="", help="Optional review note")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_approve_sva)

    p = sub.add_parser("prepare", help="build the contract-writing bundle")
    p.add_argument("--design", required=True)
    p.add_argument("--out")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_prepare)

    p = sub.add_parser("validate", help="validate the contract and its traceability")
    p.add_argument("--design", required=True)
    p.add_argument("--contract")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_validate)

    p = sub.add_parser("render", help="render standard SVA and backend monitors")
    p.add_argument("--design", required=True)
    p.add_argument("--contract")
    p.add_argument("--depth", type=int)
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_render)

    p = sub.add_parser("run", help="run all properties with the configured backend")
    p.add_argument("--design", required=True)
    p.add_argument("--contract")
    p.add_argument("--depth", type=int)
    p.add_argument("--timeout", type=int)
    p.add_argument("--jobs", type=int)
    p.add_argument("--property", action="append", default=[])
    p.add_argument("--backend", help="override formal/tools.json and design.json")
    p.add_argument("--no-induction", action="store_true")
    p.add_argument("--no-render", action="store_true")
    p.add_argument("--no-review", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_run)


    p = sub.add_parser("structural", help="run structural/elaboration/connectivity checks")
    p.add_argument("--design", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_structural)
    p = sub.add_parser("review", help="review SVA and constraints after a run")
    p.add_argument("--design", required=True)
    p.add_argument("--contract")
    p.add_argument("--results")
    p.set_defaults(func=_cmd_review)

    p = sub.add_parser("questions", help="rebuild the clarification report")
    p.add_argument("--design", required=True)
    p.set_defaults(func=_cmd_questions)

    p = sub.add_parser("rules", help="generate or check the project rule files")
    p.add_argument("--design", required=True)
    p.add_argument("--check", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_rules)

    p = sub.add_parser("tools", help="show or validate the tool configuration")
    p.add_argument("--design", required=True)
    p.add_argument("--backend")
    p.add_argument("--list", action="store_true")
    p.add_argument("--json", action="store_true")
    p.add_argument("--reset", action="store_true", help="rewrite formal/tools.json defaults")
    p.set_defaults(func=_cmd_tools)

    p = sub.add_parser("status", help="show the recorded pipeline state")
    p.add_argument("--design", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_status)




    p = sub.add_parser("waveforms", help="generate waveform snapshot evidence for properties")
    p.add_argument("--design", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_waveforms)
    p = sub.add_parser("catalog", help="generate human-readable SVA catalog report")
    p.add_argument("--design", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_catalog)
    p = sub.add_parser("matrix", help="report configuration matrix coverage")
    p.add_argument("--design", required=True)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_matrix)
    p = sub.add_parser("replay", help="replay a failing counterexample with iverilog (best effort)")
    p.add_argument("--design", required=True)
    p.add_argument("--property", required=True)
    p.add_argument("--timeout", type=int, default=60)
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_replay)
    p = sub.add_parser("report", help="rebuild reports from existing results")
    p.add_argument("--design", required=True)
    p.add_argument("--results")
    p.add_argument("--allow-stale", action="store_true",
                   help="allow rebuilding reports from stale/incomplete results")
    p.set_defaults(func=_cmd_report)

    p = sub.add_parser("regress", help="compare with the committed baseline")
    p.add_argument("--design")
    p.add_argument("--suite")
    p.add_argument("--baseline")
    p.add_argument("--results")
    p.add_argument("--contract")
    p.add_argument("--out")
    p.add_argument("--run", action="store_true", help="run verification first")
    p.add_argument("--update", action="store_true", help="write current results as baseline")
    p.add_argument("--force", action="store_true", help="allow a failing baseline update")
    p.add_argument("--allow-review-errors", action="store_true",
                   help="record a baseline despite a review requiring action")
    p.add_argument("--depth", type=int)
    p.add_argument("--timeout", type=int)
    p.add_argument("--jobs", type=int)
    p.add_argument("--backend", help="override formal/tools.json and design.json")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_regress)

    p = sub.add_parser("all", help="run the ordered pipeline through regression")
    p.add_argument("--design", required=True)
    p.add_argument("--contract")
    p.add_argument("--baseline")
    p.add_argument("--depth", type=int)
    p.add_argument("--timeout", type=int)
    p.add_argument("--jobs", type=int)
    p.add_argument("--backend", help="override formal/tools.json and design.json")
    p.add_argument("--no-induction", action="store_true")
    p.add_argument("--no-regress", action="store_true")
    p.add_argument("--update-baseline", action="store_true")
    p.add_argument("--allow-review-errors", action="store_true",
                   help="let review errors be reported without failing the pipeline")
    p.add_argument("--force", action="store_true")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_all)

    p = sub.add_parser("pipeline", help="alias for the ordered `all` flow")
    p.add_argument("--design", required=True)
    p.add_argument("--contract")
    p.add_argument("--baseline")
    p.add_argument("--depth", type=int)
    p.add_argument("--timeout", type=int)
    p.add_argument("--jobs", type=int)
    p.add_argument("--backend", help="override formal/tools.json and design.json")
    p.add_argument("--no-induction", action="store_true")
    p.add_argument("--no-regress", action="store_true")
    p.add_argument("--update-baseline", action="store_true")
    p.add_argument("--allow-review-errors", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--strict", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_pipeline)

    p = sub.add_parser("analyze", help="analyze the spec: formalizability report + SVA catalog")
    p.add_argument("--design", required=True)
    p.add_argument("--scaffold", action="store_true", help="write a skeleton spec_analysis.json")
    p.add_argument("--refresh-inventory", action="store_true",
                   help="re-read the spec and RTL into spec_points.md / rtl_modules.json "
                        "(after changing defines or sources); spec_analysis.json is not touched")
    p.add_argument("--force", action="store_true")
    p.add_argument("--no-build", action="store_true", help="validate and report only; do not build targets")
    p.add_argument("--run", action="store_true",
                   help="pre-review formal run of every target (results shown in the reports; not signoff)")
    p.add_argument("--backend", help="backend for --run (default: tools.json default, q3aformal)")
    p.add_argument("--target", action="append", default=[],
                   help="with --run: run only this target id (repeatable); other targets keep their last results")
    p.add_argument("--property", action="append", default=[],
                   help="with --run: run only this property id (repeatable) and its activation cover; "
                        "the other properties keep their last results")
    p.add_argument("--jobs", type=int)
    p.add_argument("--json", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_analyze)

    p = sub.add_parser("mutate", help="mutation testing: kill rate of the SVA on bug mutants of each target")
    p.add_argument("--design", required=True)
    p.add_argument("--target", action="append", default=[], help="only this target (repeatable)")
    p.add_argument("--max-mutants", type=int, default=20, help="mutants per target (default 20)")
    p.add_argument("--timeout", type=int, default=60, help="seconds per property per mutant (default 60)")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=_cmd_mutate)

    p = sub.add_parser("handoff", help="report ambiguities/gaps for spec, RTL and verification owners")
    p.add_argument("--design", required=True)
    p.set_defaults(func=_cmd_handoff)

    p = sub.add_parser("doctor", help="check the local toolchain and backends")
    p.add_argument("--design")
    p.add_argument("--backend", help="check this backend instead of the configured one")
    p.set_defaults(func=_cmd_doctor)

    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    from fv_tools import BackendUnavailable, EXIT_BACKEND_UNAVAILABLE
    try:
        return int(args.func(args))
    except BackendUnavailable as exc:
        eprint(str(exc))
        if exc.decision.get("artifact"):
            eprint(f"decision record: {exc.decision['artifact']}")
        return EXIT_BACKEND_UNAVAILABLE
    except FvError as exc:
        from fv_bundle import EXIT_RTL_NOT_READABLE, RtlNotReadable
        if isinstance(exc, RtlNotReadable):
            eprint(str(exc))
            return EXIT_RTL_NOT_READABLE
        if str(exc).startswith("BACKEND_UNAVAILABLE"):
            eprint(str(exc))
            eprint("USER DECISION REQUIRED - ask the user to install Q3AFORMAL or choose "
                   "another backend with --backend; do not switch automatically.")
            return EXIT_BACKEND_UNAVAILABLE
        eprint(f"error: {exc}")
        return 2
    except KeyboardInterrupt:
        eprint("interrupted")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
