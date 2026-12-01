# Workflow rules

1. The flow is: backend preflight -> spec analysis of `{{SPEC}}` (LLM, `spec_analysis.json`)
   -> `fv.py analyze` (inventory, evidence, one engine project per target,
   contract validation, render, the two review reports) -> optional pre-review
   run -> human approval of the SVA catalog -> `fv.py all` (per-target run,
   review, reports). `fv.py all` / `fv.py pipeline` is the
   canonical entry point. Individual commands record their step but do not
   replace the ordered run for signoff.
2. Q3AFORMAL is the default backend. When the selected backend is unavailable
   the CLI exits with code 3 (`BACKEND_UNAVAILABLE`). The agent must ask the
   user to install Q3AFORMAL or to choose SymbiYosys, Yosys or a commercial
   backend. It never switches backend on its own.
3. These rules are read from the skill. Results record their hash
   (`rules_sha256`). In `full` artifact mode they are also copied to
   `formal/rules/`, and a hand-edited copy fails the pipeline.
4. The spec analysis is the only place where spec points are interpreted. The
   per-target requirement and contract files under `formal/targets/` are
   generated from it and are never edited by hand.
5. A spec point the spec does not settle is partial or not formalizable, with
   the missing information, its owner (spec, rtl or engineer) and a
   recommendation in the formalizability report. The formal-sva agent must not
   answer it, guess behaviour or edit the spec/RTL.
6. Each target contract is validated before rendering. The main functions of
   every Mandatory feature must be checked by assertions on a suitable target.
7. Human gate: a human reviews `formal/reports/sva_catalog.md` and runs
   `fv.py approve-sva` (the digest is confirmed by typing or `--confirm`). The
   agent never runs it. Stale approvals are rejected.
8. A failing run, a failing comparison or a review with errors never updates the
   regression baseline without an explicit, documented flag.
9. Do not edit `formal/build`, `formal/src/generated`, `formal/results`,
   `formal/reports`, `formal/targets` or `formal/rules`; they are regenerated.
