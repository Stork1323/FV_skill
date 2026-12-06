# Spec-analysis rules

Inputs: `{{SPEC}}` and the RTL. Output: `formal/spec/spec_analysis.json`, the
only LLM-authored file.

1. Every ID-defined spec point (REQ-*, FEAT-*, SVA-*, COV-*, ...) appears in the
   `spec_ids` of at least one item; `fv.py analyze` fails otherwise. Normative
   sentences with no ID that no item cites are listed in the formalizability
   report.
2. Each item has a verdict (`formalizable`, `partially_formalizable`,
   `not_formalizable`), a `reason_class` and a reason. Partial and
   not-formalizable items list the `missing` information, who must supply it
   (`spec`, `rtl` or `engineer`) and a recommendation.
3. Never guess. A behaviour the spec does not settle is a missing-information or
   ambiguity item for its owner. formal-sva does not answer it.
4. `quote` is verbatim inside the cited `source` lines.
5. Formalize the main functions (counters, FIFOs, FSMs, handshakes, datapaths).
   "Internal" is not a reason to give up: use a sub-module target whose ports
   expose the behaviour, or a spec model. A combinational sub-module is a target
   too (no `clock`/`reset`: it is checked inside its clocked parent, on the
   parent's corresponding clock); never add debug ports to the RTL to reach it.
6. Spec models encode the spec's rules, never a copy of the RTL logic.
7. A target that instantiates modules with no RTL (black boxes) is refused. Add
   the models to `rtl.sources`.
8. A failing property is kept and explained (`findings`, with an owner) unless it
   misstates the spec. Never weaken it to make it pass.
9. One behaviour, one property. When several spec points state the same check,
   write it once and list its id in the other items' `covered_by`; `analyze`
   rejects properties of one target with the same meaning (`PROPERTY_DUPLICATE`).
