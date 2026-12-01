"""Handoff report: everything formal-sva found but must not resolve itself.

The formal-sva agent never answers its own clarification questions, never
guesses missing behaviour and never edits the spec or RTL.  Instead every
ambiguity, gap and suspicious result is routed to the party that can resolve it:

* ``spec``         -> the spec-generation skill / spec engineer / architect
* ``rtl``          -> the RTL-generation skill / RTL engineer
* ``verification`` -> the verification engineer (environment, bounds, tool)

``formal/reports/handoff.json`` is machine-readable so an orchestrating agent
can dispatch items to the spec/RTL skills; ``handoff.md`` is for humans.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fv_common import project_root, rel_to, write_json, write_text

HANDOFF_SCHEMA_VERSION = "1.0"

OWNER_ROUTE = {
    "spec_agent": ("spec", "spec_generation_skill"),
    "spec_engineer": ("spec", "spec_engineer"),
    "architecture_engineer": ("spec", "architecture_engineer"),
    "rtl_agent": ("rtl", "rtl_generation_skill"),
    "rtl_engineer": ("rtl", "rtl_engineer"),
    "verification_engineer": ("verification", "verification_engineer"),
}
CHANNEL = {
    "spec": ("Resolve in the specification (preferred) and re-run extraction, or record a "
             "human/spec-skill answer in formal/spec/answers.json with answered_by and "
             "question_sha256."),
    "rtl": ("Confirm whether the RTL or the requirement is wrong; fix the RTL through the "
            "RTL-generation skill/engineer, or route a spec question if the spec is unclear."),
    "verification": ("Review the environment assumptions, reset sequence, depth/bound or tool "
                     "setup; do not weaken an assertion to make it pass."),
}
RULE = ("formal-sva reports these items and stops. It must not answer questions, guess "
        "behaviour, weaken properties, or edit the spec/RTL to make checks pass.")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _route(owner: str) -> tuple[str, str]:
    return OWNER_ROUTE.get(str(owner or ""), ("spec", str(owner or "spec_engineer")))


def build(manifest: dict[str, Any], questions: dict[str, Any] | None = None,
          results: dict[str, Any] | None = None,
          contract_gaps: list[dict[str, Any]] | None = None,
          domains: dict[str, Any] | None = None) -> dict[str, Any]:
    items: list[dict[str, Any]] = []

    def add(kind: str, owner: str, blocking: bool, summary: str, *, requirement: str = "",
            feature: str = "", prop: str = "", evidence: str = "", detail: str = "",
            ref: str = "") -> None:
        group, recipient = _route(owner)
        items.append({
            "id": f"H-{len(items) + 1:03d}",
            "kind": kind,
            "group": group,
            "recipient": recipient,
            "owner": owner,
            "blocking": bool(blocking),
            "requirement": requirement or None,
            "feature": feature or None,
            "property": prop or None,
            "summary": summary,
            "detail": detail or None,
            "evidence": evidence or None,
            "reference": ref or None,
            "resolution": CHANNEL[group],
        })

    # 1. Ambiguity found during extraction / contract writing.
    for q in (questions or {}).get("questions") or []:
        if q.get("status") == "answered":
            continue
        add("clarification", str(q.get("owner") or "spec_agent"),
            q.get("severity") == "blocking", str(q.get("question") or ""),
            requirement=str(q.get("requirement") or ""), feature=str(q.get("feature") or ""),
            evidence=str(q.get("evidence") or ""),
            detail=str(q.get("why") or ""), ref=str(q.get("id") or ""))

    # 2. Contract gaps: features the SVA cannot yet demonstrate.
    for g in contract_gaps or []:
        add(str(g.get("code") or "contract_gap").lower(), "verification_engineer",
            g.get("severity") == "error", str(g.get("message") or ""),
            feature=str(g.get("feature") or ""),
            requirement=", ".join(g.get("requirements") or []))

    # 3. Results that need an owner's decision.
    res = results or {}
    for p in res.get("properties") or []:
        status = str(p.get("status") or "")
        pid = str(p.get("id") or "")
        rid = str(p.get("req") or "")
        fid = str(p.get("feature") or "")
        sev_err = (p.get("severity") or "error") == "error"
        cex = ""
        if p.get("counterexample"):
            cex = "; ".join(str(x) for x in (p.get("counterexample") or [])[:4])
        if status == "FAIL" and p.get("role") == "assert":
            add("counterexample", "rtl_agent", True,
                f"{pid} fails: the RTL violates {rid} as formalized, or the requirement was "
                "misread. Decide which is wrong.", requirement=rid, feature=fid, prop=pid,
                evidence=str((p.get("evidence") or {}).get("quote") or ""),
                detail=cex or str(p.get("triage") or ""),
                ref=str((p.get("waveform") or {}).get("vcd") or p.get("log") or ""))
        elif status == "VACUOUS_PASS":
            act = p.get("activation") or {}
            add("vacuous_pass", "verification_engineer", True,
                f"{pid} passed vacuously: its trigger `{act.get('condition') or ''}` is never "
                "reached. Check assumptions/reset/depth; if the scenario is legal per the "
                "spec, the RTL may not implement it.", requirement=rid, feature=fid, prop=pid)
        elif status == "VACUOUS" and p.get("role") == "assume":
            add("unsatisfiable_assumption", "verification_engineer", True,
                f"assumption {pid} is never active/satisfiable; every proof under it is suspect.",
                requirement=rid, feature=fid, prop=pid)
        elif status in ("NOT_REACHED_WITHIN_BOUND", "UNREACHABLE") and p.get("role") == "cover":
            if p.get("auto"):
                continue  # reported through the assertion it activates
            add("scenario_not_reached", "rtl_agent" if sev_err else "verification_engineer",
                sev_err, f"cover {pid} ({p.get('title') or ''}) was not reached within depth "
                f"{p.get('depth')}: the RTL may not implement the scenario, or the bound/"
                "assumptions are too tight.", requirement=rid, feature=fid, prop=pid)
        elif status in ("ERROR", "TIMEOUT"):
            add("tool_" + status.lower(), "verification_engineer", sev_err,
                f"{pid} ended {status}: {str(p.get('error') or p.get('status_reason') or '')[:300]}",
                requirement=rid, feature=fid, prop=pid, ref=str(p.get("log") or ""))
        elif status == "BMC_PASS" and p.get("role") == "assert":
            add("bounded_only", "verification_engineer", False,
                f"{pid} holds only up to depth {p.get('effective_depth') or (p.get('config') or {}).get('depth') or p.get('depth')} (not proven); add helper "
                "invariants or raise the bound, or document it in scope.not_proven.",
                requirement=rid, feature=fid, prop=pid)
        elif (p.get("activation") or {}).get("status") == "UNCHECKED" and p.get("role") == "assert":
            add("activation_unchecked", "verification_engineer", False,
                f"{pid} has no activation witness; its pass may be vacuous.",
                requirement=rid, feature=fid, prop=pid)

    for f in (res.get("feature_correctness") or {}).get("features") or []:
        if f.get("verdict") in ("DEMONSTRATED", "FAILING"):
            continue  # FAILING is already itemised per property above
        owner = "spec_agent" if f.get("verdict") == "BLOCKED_BY_QUESTION" else "verification_engineer"
        add("feature_" + str(f.get("verdict")).lower(), owner, bool(f.get("blocking")),
            f"feature {f.get('id')} is {f.get('verdict')}: " + "; ".join(f.get("reasons") or []),
            feature=str(f.get("id") or ""))

    dcov = (res.get("feature_correctness") or {}).get("domain_coverage") or {}
    for d in dcov.get("domains") or [] if dcov.get("multi_domain") else []:
        if d.get("verdict") in ("NOT_CHECKED", "NOT_EXERCISED"):
            add("domain_" + str(d["verdict"]).lower(), "verification_engineer", True,
                f"clock domain {d['domain']} ({d.get('signal') or 'internal'}) is {d['verdict']}: "
                "no activated assertion verifies the logic in this domain.")
    for x in (domains or {}).get("crossings") or []:
        if x.get("severity") == "error":
            add("cdc_" + str(x.get("class")), "rtl_agent", False,
                f"{x.get('id')} {x.get('class')}: {', '.join(x.get('source') or [])} "
                f"({', '.join(x.get('from_domains') or [])}) -> {x.get('destination')} "
                f"({x.get('to_domain')}), width {x.get('width')}. Confirm the crossing is safe "
                "(synchronizer, gray code, handshake or quasi-static) or fix the RTL.",
                ref=str(x.get("src") or ""))
    for m in (domains or {}).get("mismatches") or []:
        add("domain_declaration", "verification_engineer", True,
            f"clock/reset declaration does not match the RTL: {m}")

    by_group: dict[str, int] = {}
    for it in items:
        by_group[it["group"]] = by_group.get(it["group"], 0) + 1
    return {
        "schema_version": HANDOFF_SCHEMA_VERSION,
        "generated_at": _now(),
        "design": (res.get("design") or (questions or {}).get("design") or {}),
        "rule": RULE,
        "status": ("BLOCKED" if any(i["blocking"] for i in items)
                   else ("OPEN" if items else "CLEAR")),
        "summary": {
            "items": len(items),
            "blocking": sum(1 for i in items if i["blocking"]),
            "by_group": by_group,
        },
        "items": items,
    }


def markdown(doc: dict[str, Any]) -> str:
    s = doc.get("summary") or {}
    lines = [
        "# Formal handoff: items for spec, RTL and verification owners",
        "",
        f"- **Status:** **{doc.get('status')}**",
        f"- **Items:** {s.get('items', 0)} (blocking: {s.get('blocking', 0)})",
        "",
        f"> {doc.get('rule')}",
        "",
    ]
    titles = {"spec": "Spec owner (spec-generation skill / spec engineer / architect)",
              "rtl": "RTL owner (RTL-generation skill / RTL engineer)",
              "verification": "Verification engineer"}
    for group in ("spec", "rtl", "verification"):
        group_items = [i for i in doc.get("items") or [] if i["group"] == group]
        if not group_items:
            continue
        lines.append(f"## {titles[group]}")
        lines.append("")
        lines.append(f"_How to resolve:_ {CHANNEL[group]}")
        lines.append("")
        lines.append("| ID | Blocking | Kind | Req | Feature | Property | Item |")
        lines.append("|---|---|---|---|---|---|---|")
        for i in group_items:
            text = str(i.get("summary") or "").replace("|", "/").replace("\n", " ")
            lines.append(f"| `{i['id']}` | {'**yes**' if i['blocking'] else 'no'} | {i['kind']} | "
                         f"{i.get('requirement') or ''} | {i.get('feature') or ''} | "
                         f"{i.get('property') or ''} | {text} |")
        lines.append("")
    if not doc.get("items"):
        lines.append("Nothing to hand off.")
        lines.append("")
    return "\n".join(lines)


def write(manifest: dict[str, Any], doc: dict[str, Any]) -> dict[str, str]:
    root = project_root(manifest)
    reports = Path(manifest["_paths"]["reports"])
    paths = {"handoff_json": reports / "handoff.json", "handoff_md": reports / "handoff.md"}
    doc["artifacts"] = {k: rel_to(root, v) for k, v in paths.items()}
    write_json(paths["handoff_json"], doc)
    from fv_common import is_engine_target
    if is_engine_target(manifest):
        doc["artifacts"].pop("handoff_md", None)
    else:
        write_text(paths["handoff_md"], markdown(doc))
    return doc["artifacts"]
