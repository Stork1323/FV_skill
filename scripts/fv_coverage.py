"""Functional-correctness coverage: do the SVA actually demonstrate each feature?

A passing assertion only demonstrates behaviour when (1) it was activated, i.e.
its trigger/guard is reachable under the environment assumptions, and (2) the
feature it belongs to is actually exercised.  This module

* links every assertion to an activation witness (an explicit cover with the
  same activation condition, an auto-rendered ``ACT-*`` cover, or a backend
  vacuity check) and downgrades a pass with an unreachable trigger to
  ``VACUOUS_PASS``;
* computes a per-feature verdict (``DEMONSTRATED`` ... ``NOT_CHECKED``);
* finds contract gaps before any proof runs (a mandatory feature with clear,
  temporal requirements but no check).

Nothing here changes a FAIL into a pass; it only makes weak evidence visible.
"""

from __future__ import annotations

import re
from typing import Any

PASSING = ("PROVEN", "BMC_PASS")
NOT_REACHED = ("NOT_REACHED_WITHIN_BOUND", "UNREACHABLE", "PROVEN_UNREACHABLE")
BAD = ("FAIL", "ERROR", "TIMEOUT", "VACUOUS_PASS", "INCOMPLETE_OBLIGATION", "VACUOUS")
TEMPORAL_HINTS = ("always", "next", "response", "stability", "reset_value")

# Verdicts in order of severity (first = worst).
VERDICTS = (
    "FAILING",              # a check failed, errored, timed out or passed vacuously
    "BLOCKED_BY_QUESTION",  # ambiguity must be resolved by spec/RTL owner first
    "NOT_CHECKED",          # no assertion checks the feature
    "NOT_EXERCISED",        # no witness shows the feature ever happens
    "PARTIAL",              # some clauses unformalized / activation unchecked
    "BOUNDED",              # all checks pass, some only within the BMC bound
    "DEMONSTRATED",         # proven, activated and exercised
)
BLOCKING_VERDICTS = ("FAILING", "BLOCKED_BY_QUESTION", "NOT_CHECKED", "NOT_EXERCISED")


def _norm(expr: Any) -> str:
    text = re.sub(r"\s+", "", str(expr or ""))
    # Strip one level of redundant outer parentheses repeatedly.
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        balanced = True
        for i, ch in enumerate(text):
            depth += ch == "("
            depth -= ch == ")"
            if depth == 0 and i != len(text) - 1:
                balanced = False
                break
        if not balanced:
            break
        text = text[1:-1]
    return text


def activation_condition(prop: dict[str, Any]) -> str:
    """The condition that must be reachable for an assertion to mean anything."""
    parts = [str(prop.get(k)) for k in ("when", "trigger") if prop.get(k)]
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return " && ".join(f"({p})" for p in parts)


def _is_mandatory(feature: dict[str, Any]) -> bool:
    return str(feature.get("class") or "").lower().startswith("mand")


def apply_activation(properties: list[dict[str, Any]]) -> dict[str, Any]:
    """Annotate assertions with their activation evidence (in place).

    Returns a summary.  An assertion that passed while its witness was not
    reached becomes ``VACUOUS_PASS`` (its original status is kept in
    ``pre_vacuity_status``).
    """
    by_id = {str(p.get("id")): p for p in properties}
    covers = [p for p in properties if p.get("role") == "cover"]
    cover_by_cond: dict[str, list[dict[str, Any]]] = {}
    for c in covers:
        if c.get("when") and c.get("expr"):
            key = _norm(f"({c.get('when')}) && ({c.get('expr')})")
        else:
            key = _norm(c.get("expr") or c.get("when"))
        cover_by_cond.setdefault(key, []).append(c)
    summary = {"witnessed": 0, "vacuous": 0, "unchecked": 0, "unconditional": 0,
               "backend_checked": 0}
    for p in properties:
        if p.get("role") != "assert":
            continue
        cond = activation_condition(p)
        if not cond:
            p["activation"] = {"status": "UNCONDITIONAL",
                               "note": "assertion has no trigger/guard; it is checked on every cycle"}
            summary["unconditional"] += 1
            continue
        backend_vac = str(p.get("vacuity") or "").upper()
        witness: dict[str, Any] | None = None
        auto = [c for c in covers if str(c.get("activates") or "") == str(p.get("id"))]
        if auto:
            witness = auto[0]
        elif p.get("activated_by") and str(p.get("activated_by")) in by_id:
            witness = by_id[str(p.get("activated_by"))]
        else:
            same = [c for c in cover_by_cond.get(_norm(cond), [])
                    if str(c.get("req")) == str(p.get("req"))] or cover_by_cond.get(_norm(cond), [])
            witness = same[0] if same else None
        if p.get("status") == "VACUOUS_PASS" or backend_vac in ("DETECTED", "VACUOUS"):
            p.setdefault("pre_vacuity_status", p.get("status"))
            p["status"] = "VACUOUS_PASS"
            p["activation"] = {"status": "UNREACHABLE", "source": "backend",
                               "condition": cond}
            summary["vacuous"] += 1
            continue
        if witness is None:
            if backend_vac in ("NOT_DETECTED", "CHECKED", "ACTIVATED"):
                p["activation"] = {"status": "WITNESSED", "source": "backend", "condition": cond}
                summary["backend_checked"] += 1
            else:
                p["activation"] = {"status": "UNCHECKED", "condition": cond,
                                   "note": "no cover of the trigger/guard was run; a pass may be vacuous"}
                summary["unchecked"] += 1
            continue
        wstatus = str(witness.get("status") or "")
        if wstatus == "COVERED":
            p["activation"] = {"status": "WITNESSED", "source": "cover",
                               "witness": witness.get("id"), "condition": cond}
            summary["witnessed"] += 1
        elif wstatus in NOT_REACHED:
            # Vacuous when the trigger is proven unreachable, or when a bounded
            # pass never saw its trigger inside the same bound.  An unbounded
            # proof whose trigger was merely not reached within the cover depth
            # is not shown vacuous, but its activation is still unproven.
            vacuous = p.get("status") in PASSING and (
                wstatus == "PROVEN_UNREACHABLE" or p.get("status") == "BMC_PASS")
            if vacuous:
                p["activation"] = {"status": "UNREACHABLE", "source": "cover",
                                   "witness": witness.get("id"), "condition": cond,
                                   "witness_status": wstatus}
                p["pre_vacuity_status"] = p.get("status")
                p["status"] = "VACUOUS_PASS"
                summary["vacuous"] += 1
            else:
                p["activation"] = {"status": "UNCHECKED", "source": "cover",
                                   "witness": witness.get("id"), "condition": cond,
                                   "witness_status": wstatus,
                                   "note": (f"activation witness {witness.get('id')} not reached "
                                            f"within depth {witness.get('depth')}; raise the "
                                            "depth until the trigger is reached, or report why "
                                            "the scenario is impossible")}
                summary["unchecked"] += 1
        else:
            p["activation"] = {"status": "UNCHECKED", "source": "cover",
                               "witness": witness.get("id"), "condition": cond,
                               "witness_status": wstatus,
                               "note": f"activation witness ended {wstatus or 'without a result'}"}
            summary["unchecked"] += 1
    return summary


def feature_correctness(bundle: dict[str, Any], requirements: list[dict[str, Any]],
                        properties: list[dict[str, Any]],
                        questions: dict[str, Any] | None = None) -> dict[str, Any]:
    """Per-feature verdict: is each feature's function demonstrated by the SVA?"""
    req_map = {str(r.get("id")): r for r in requirements}
    props_by_req: dict[str, list[dict[str, Any]]] = {}
    for p in properties:
        props_by_req.setdefault(str(p.get("req")), []).append(p)
    open_q_reqs = {str(q.get("requirement")) for q in (questions or {}).get("questions") or []
                   if q.get("status") != "answered"}
    clarity = {str(r.get("id")): str(r.get("clarity") or "clear")
               for r in bundle.get("requirements") or []}
    rows: list[dict[str, Any]] = []
    for feat in bundle.get("features") or []:
        fid = str(feat.get("id"))
        rids = [str(x) for x in feat.get("requirements") or []]
        reqs = [req_map[r] for r in rids if r in req_map]
        fprops = [p for r in rids for p in props_by_req.get(r, [])]
        asserts = [p for p in fprops if p.get("role") == "assert"]
        covers = [p for p in fprops if p.get("role") == "cover"]
        reasons: list[str] = []
        failing = sorted({str(p.get("id")) for p in fprops if p.get("status") in BAD})
        failing_reqs = sorted({str(r.get("id")) for r in reqs if r.get("status") in BAD})
        unclear = sorted(r for r in rids if clarity.get(r, "clear") != "clear" or r in open_q_reqs)
        unformalized = sorted(str(r.get("id")) for r in reqs if r.get("disposition") in (
            "not_formalizable", "out_of_scope", "partially_formalized", "missing", ""))
        unchecked_act = sorted(str(p.get("id")) for p in asserts
                               if (p.get("activation") or {}).get("status") == "UNCHECKED")
        bounded = sorted(str(p.get("id")) for p in asserts if p.get("status") == "BMC_PASS")
        exercised = [str(c.get("id")) for c in covers if c.get("status") == "COVERED"]
        # A scenario cover (explicit, not an auto activation witness) shows the feature's
        # function happening; activation witnesses only show each check was triggered.
        scenario = [str(c.get("id")) for c in covers
                    if c.get("status") == "COVERED" and not c.get("auto")]
        exercised += [str(p.get("id")) for p in asserts
                      if (p.get("activation") or {}).get("status") == "WITNESSED"
                      or ((p.get("activation") or {}).get("status") == "UNCONDITIONAL"
                          and p.get("status") in PASSING)]
        if failing or failing_reqs:
            verdict = "FAILING"
            reasons.append("failing/vacuous/inconclusive checks: " + ", ".join(failing or failing_reqs))
        elif unclear and not asserts:
            verdict = "BLOCKED_BY_QUESTION"
            reasons.append("requirements need clarification before they can be checked: " + ", ".join(unclear))
        elif not asserts:
            verdict = "NOT_CHECKED"
            reasons.append("no assertion checks this feature")
        elif not exercised:
            verdict = "NOT_EXERCISED"
            reasons.append("no cover/activation witness shows the feature is ever exercised")
        elif unformalized or unchecked_act or unclear or not scenario:
            verdict = "PARTIAL"
            if unformalized:
                reasons.append("requirements not fully formalized: " + ", ".join(unformalized))
            if unchecked_act:
                reasons.append("assertions without activation witness: " + ", ".join(unchecked_act))
            if unclear:
                reasons.append("requirements awaiting clarification: " + ", ".join(unclear))
            if not scenario:
                reasons.append("no cover of the feature's main scenario was reached (activation "
                               "witnesses only show the checks were triggered)")
        elif bounded:
            verdict = "BOUNDED"
            reasons.append("bounded only (not proven): " + ", ".join(bounded))
        else:
            verdict = "DEMONSTRATED"
        rows.append({
            "id": fid,
            "text": feat.get("text"),
            "class": feat.get("class"),
            "mandatory": _is_mandatory(feat),
            "verdict": verdict,
            "blocking": _is_mandatory(feat) and verdict in BLOCKING_VERDICTS,
            "requirements": rids,
            "assertions": [str(p.get("id")) for p in asserts],
            "covers": [str(c.get("id")) for c in covers],
            "exercised_by": sorted(set(exercised)),
            "scenario_covers": sorted(set(scenario)),
            "failing": failing,
            "unclear": unclear,
            "unformalized": unformalized,
            "activation_unchecked": unchecked_act,
            "bounded_only": bounded,
            "reasons": reasons,
        })
    counts = {v: sum(1 for r in rows if r["verdict"] == v) for v in VERDICTS}
    return {
        "schema_version": "1.0",
        "features": rows,
        "summary": {
            "features": len(rows),
            "mandatory": sum(1 for r in rows if r["mandatory"]),
            "demonstrated": counts["DEMONSTRATED"],
            "blocking": sum(1 for r in rows if r["blocking"]),
            "verdicts": counts,
        },
    }


def contract_gaps(bundle: dict[str, Any], contract: dict[str, Any]) -> list[dict[str, Any]]:
    """Pre-run check: mandatory features whose clear, temporal requirements have no check.

    A clear requirement with a temporal proposed property (``always``, ``next``,
    ``response``, ``stability``, ``reset_value``) in a mandatory feature must be
    checked by at least one assertion, or carry an explicit, reasoned
    disposition that the handoff report surfaces for review.
    """
    gaps: list[dict[str, Any]] = []
    c_reqs = {str(r.get("id")): r for r in contract.get("requirements") or []}
    props_by_req: dict[str, list[dict[str, Any]]] = {}
    for p in contract.get("properties") or []:
        props_by_req.setdefault(str(p.get("req")), []).append(p)
    b_reqs = {str(r.get("id")): r for r in bundle.get("requirements") or []}
    for feat in bundle.get("features") or []:
        if not _is_mandatory(feat):
            continue
        rids = [str(x) for x in feat.get("requirements") or []]
        asserts = [p for r in rids for p in props_by_req.get(r, []) if p.get("role") == "assert"]
        covers = [p for r in rids for p in props_by_req.get(r, []) if p.get("role") == "cover"]
        clear_temporal = [r for r in rids
                          if str((b_reqs.get(r) or {}).get("clarity") or "clear") == "clear"
                          and str((b_reqs.get(r) or {}).get("sva_hint") or "").lower() in TEMPORAL_HINTS]
        if not asserts and clear_temporal:
            gaps.append({
                "code": "FEATURE_NOT_CHECKED",
                "severity": "error",
                "feature": feat.get("id"),
                "requirements": clear_temporal,
                "message": (f"mandatory feature {feat.get('id')} has clear temporal "
                            f"requirement(s) {', '.join(clear_temporal)} but no assertion; "
                            "formalize them, or report why they cannot be checked "
                            "(a question to the spec/RTL owner), never drop them silently"),
            })
        elif asserts and not covers:
            gaps.append({
                "code": "FEATURE_NO_COVER",
                "severity": "warning",
                "feature": feat.get("id"),
                "requirements": rids,
                "message": (f"mandatory feature {feat.get('id')} has no explicit cover; "
                            "add a cover of the feature's main scenario (auto activation "
                            "covers only prove the triggers are reachable)"),
            })
        for r in rids:
            disp = str((c_reqs.get(r) or {}).get("disposition") or "")
            if r in clear_temporal and disp in ("not_formalizable", "out_of_scope"):
                gaps.append({
                    "code": "CLEAR_REQUIREMENT_EXCLUDED",
                    "severity": "warning",
                    "feature": feat.get("id"),
                    "requirements": [r],
                    "message": (f"{r} is clear and temporal but marked {disp}; "
                                "the exclusion is reported for engineer review"),
                })
    dc = domain_coverage(bundle, contract)
    if dc["multi_domain"]:
        for row in dc["domains"]:
            if row["verdict"] == "NOT_CHECKED":
                gaps.append({
                    "code": "DOMAIN_NOT_CHECKED",
                    "severity": "warning",
                    "feature": None,
                    "requirements": [],
                    "message": (f"clock domain {row['domain']} ({row.get('signal') or 'internal'}"
                                f"{', %s flops' % row['flops'] if row.get('flops') else ''}) has no "
                                "assertion; its behaviour is unverified"),
                })
        domains = _domain_table(bundle, contract)
        cross_pairs = set()
        for p in contract.get("properties") or []:
            rd = response_domain(p, domains)
            if rd:
                cross_pairs.add((prop_domain(p, domains), rd))
        sig_to_domain = {str(d.get("signal")): d["domain"] for d in domains}
        for x in dc["crossings"]:
            if x.get("class") == "async_reset_crossing":
                continue
            to_d = sig_to_domain.get(str(x.get("to_domain")), str(x.get("to_domain")))
            from_ds = {sig_to_domain.get(str(f), str(f)) for f in x.get("from_domains") or []}
            if not any((f, to_d) in cross_pairs for f in from_ds):
                gaps.append({
                    "code": "CDC_CROSSING_UNCHECKED",
                    "severity": "warning",
                    "feature": None,
                    "requirements": [],
                    "message": (f"crossing {x.get('id')} ({', '.join(x.get('source') or [])} -> "
                                f"{x.get('destination')}, {x.get('class')}) has no cross-domain "
                                "property; add a `response` with `response_domain` for the "
                                "handshake the spec defines, or report why it needs none"),
                })
    return gaps


def _domain_table(bundle: dict[str, Any], contract: dict[str, Any]) -> list[dict[str, Any]]:
    """Declared clock domains with the signals that identify them."""
    design = (contract or {}).get("design") or {}
    clocks = design.get("clocks") or (bundle.get("design") or {}).get("clocks") or []
    if not clocks:
        clk = design.get("clock") or (bundle.get("design") or {}).get("clock") or {}
        if clk.get("signal"):
            clocks = [{"name": clk.get("signal"), "signal": clk.get("signal"),
                       "domain": clk.get("signal")}]
    flops = {str(c.get("signal")): int(c.get("flops") or 0)
             for c in (bundle.get("domains") or {}).get("clocks") or [] if c.get("signal")}
    out = []
    for c in clocks:
        name = str(c.get("domain") or c.get("name") or c.get("signal"))
        out.append({"domain": name, "clock": c.get("name"), "signal": c.get("signal"),
                    "flops": flops.get(str(c.get("signal")), None),
                    "derived": bool(c.get("source"))})
    return out


def prop_domain(prop: dict[str, Any], domains: list[dict[str, Any]]) -> str:
    """Resolve a property's (source) domain name against the declared domains."""
    if prop.get("domain"):
        return str(prop["domain"])
    clk = prop.get("clock")
    if isinstance(clk, dict):
        clk = clk.get("name") or clk.get("signal")
    for d in domains:
        if clk and str(clk) in (str(d.get("clock")), str(d.get("signal")), d["domain"]):
            return d["domain"]
    return domains[0]["domain"] if len(domains) == 1 else ""


def response_domain(prop: dict[str, Any], domains: list[dict[str, Any]]) -> str:
    rd = prop.get("response_domain") or prop.get("response_clock")
    if isinstance(rd, dict):
        rd = rd.get("name") or rd.get("signal")
    if not rd:
        return ""
    for d in domains:
        if str(rd) in (d["domain"], str(d.get("clock")), str(d.get("signal"))):
            return d["domain"]
    return str(rd)


def domain_coverage(bundle: dict[str, Any], contract: dict[str, Any],
                    properties: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Is every clock domain that holds state checked (and, after a run, activated)?"""
    domains = _domain_table(bundle, contract)
    props = properties if properties is not None else list((contract or {}).get("properties") or [])
    rows = []
    for d in domains:
        mine = [p for p in props if prop_domain(p, domains) == d["domain"]
                or response_domain(p, domains) == d["domain"]]
        asserts = [p for p in mine if p.get("role") == "assert"]
        witnessed = [p for p in mine if p.get("status") == "COVERED"
                     or (p.get("activation") or {}).get("status") in ("WITNESSED", "UNCONDITIONAL")]
        cross = [p for p in asserts if response_domain(p, domains)
                 and response_domain(p, domains) != prop_domain(p, domains)]
        if not asserts:
            verdict = "NOT_CHECKED" if (d.get("flops") or 0) > 0 or d.get("flops") is None else "NO_STATE"
        elif properties is not None and not witnessed:
            verdict = "NOT_EXERCISED"
        else:
            verdict = "CHECKED"
        rows.append({**d, "verdict": verdict, "assertions": [str(p.get("id")) for p in asserts],
                     "cross_domain": [str(p.get("id")) for p in cross],
                     "witnessed_by": [str(p.get("id")) for p in witnessed]})
    crossings = (bundle.get("domains") or {}).get("crossings") or []
    return {"multi_domain": len(domains) > 1, "domains": rows, "crossings": crossings}


def markdown(doc: dict[str, Any]) -> str:
    s = doc.get("summary") or {}
    lines = [
        "# Feature correctness",
        "",
        f"Features: {s.get('features', 0)} (mandatory {s.get('mandatory', 0)}), "
        f"demonstrated: {s.get('demonstrated', 0)}, blocking: {s.get('blocking', 0)}",
        "",
        "A feature is DEMONSTRATED only when every requirement is formalized, every "
        "assertion is proven and activated (its trigger is reachable), and at least "
        "one witness shows the feature happening.",
        "",
        "| Feature | Class | Verdict | Assertions | Exercised by | Why |",
        "|---|---|---|---|---|---|",
    ]
    for r in doc.get("features") or []:
        why = "; ".join(r.get("reasons") or []) or "-"
        lines.append(
            f"| `{r['id']}` | {r.get('class') or ''} | **{r['verdict']}**"
            f"{' (blocking)' if r.get('blocking') else ''} | {len(r.get('assertions') or [])} | "
            f"{', '.join(r.get('exercised_by') or []) or '-'} | {why.replace('|', '/')} |")
    dc = doc.get("domain_coverage") or {}
    if dc.get("multi_domain"):
        lines += ["", "## Clock domains", "",
                  "| Domain | Signal | Flops | Verdict | Assertions | Cross-domain | Witnessed by |",
                  "|---|---|---:|---|---:|---|---|"]
        for r in dc.get("domains") or []:
            lines.append(f"| `{r['domain']}` | `{r.get('signal') or '-'}` | {r.get('flops') if r.get('flops') is not None else '?'} | "
                         f"**{r['verdict']}** | {len(r.get('assertions') or [])} | "
                         f"{', '.join(r.get('cross_domain') or []) or '-'} | "
                         f"{', '.join(r.get('witnessed_by') or [])[:120] or '-'} |")
        if dc.get("crossings"):
            lines += ["", "Crossings (structural): " + ", ".join(
                f"{x.get('id')} {x.get('class')}" for x in dc["crossings"])]
    lines.append("")
    return "\n".join(lines)
