# Report rules

Every report has a JSON document with a `schema_version` and a Markdown view
generated from it. Do not summarize only in prose. Reports are written once, at
project level, in `formal/reports/`; nothing else is written there.

| Artifact | Content | Reader |
|---|---|---|
| `summary.json/.md` | entry point: run mode, signoff readiness, features, targets, what needs attention with evidence links | everyone |
| `formalizability.json/.md` | every spec point: verdict, reason, missing information and its owner, SVA, result | spec owner, verification engineer |
| `sva_catalog.json/.md` | every SVA: native SystemVerilog, spec models, spec point, verbatim evidence, result | SVA reviewer (human gate) |
| `handoff.json/.md` | open items formal-sva must not resolve, routed to the spec, RTL and verification owners | owners, orchestrating agents |
| `cdc.json/.md` | clock/reset domains and crossings | verification and RTL engineers |
| `junit.xml` | CI result, one test suite per target | CI |
| `waveforms/<ID>.vcd/.gtkw` | real counterexamples and explicit cover witnesses | triage |

The per-target engine projects under `formal/targets/<id>/` are a regenerated
work area. Their `results/formal_results.json` is the machine record; do not cite
anything else there.

Rules:

1. Every property row carries the spec point, kind, role, status and, for a
   bounded result, the depth.
2. Every failure carries a triage sentence and links to its counterexample
   waveform or log.
3. Unformalized spec points are listed explicitly; they never disappear into a
   percentage.
4. `PROVEN`, `BMC_PASS`, `VACUOUS_PASS`, `COVERED`, `NOT_REACHED_WITHIN_BOUND`,
   `PROVEN_UNREACHABLE`, `ASSUMED` and `VACUOUS` are distinct words with distinct
   meanings.
5. Open items name an owner and say whether they block signoff. An answered
   question stays in the JSON with its answer.
6. Markdown tables are stable: column order does not change between runs.
7. The final summary leads with the feature table. A feature is called verified
   only when all its properties are `PROVEN`/`COVERED` in the ordered run after
   approval. A pre-review run is labelled as a preview.
8. Waveforms come from the solver. Synthetic waveforms are never written in
   concise mode, and are labelled `SYNTHETIC` and never cited as evidence in full
   mode.
