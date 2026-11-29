# Report rules

Every report has a JSON document with a `schema_version` and a Markdown view
generated from it. Do not summarize only in prose.

Required artifacts:

| Artifact | Format | Owner |
|---|---|---|
| `formal/spec/requirements.md` | extraction Markdown | spec agent / spec engineer + verification engineer |
| `formal/spec/requirements.json` | normalized extraction | deterministic script |
| `formal/reports/questions.json/.md` | clarification questions | spec agent / spec engineer / architecture / RTL |
| `formal/reports/handoff.json/.md` | items formal-sva must not resolve, routed to spec/RTL/verification owners | deterministic script |
| `formal/reports/feature_correctness.json/.md` | per-feature verdict (DEMONSTRATED ... NOT_CHECKED) | deterministic script |
| `formal/results/formal_results.json` | run results | verification engineer |
| `formal/reports/report.json/.md` | verification report | verification engineer |
| `formal/reports/junit.xml` | CI result | CI |
| `formal/reports/sva_review.json/.md` | SVA and constraint review | verification engineer |
| `formal/reports/regression.json/.md` | regression comparison | CI / reviewer |
| `formal/reports/regression-junit.xml` | CI regression result | CI |

Rules:

1. Every property row carries requirement, kind, role, depth, phase results,
   status, elapsed time and evidence.
2. Every failure carries a triage sentence and the counterexample or log path.
3. Unformalized requirements are listed explicitly; they never disappear into
   a percentage.
4. `PROVEN`, `BMC_PASS`, `VACUOUS_PASS`, `COVERED`, `NOT_REACHED_WITHIN_BOUND`,
   `PROVEN_UNREACHABLE`, `ASSUMED` and `VACUOUS` are distinct words with
   distinct meanings.
7. The final summary leads with the feature-correctness table. A feature is
   called verified only when its verdict is `DEMONSTRATED`.
8. Synthetic waveforms are labelled `SYNTHETIC` and are never cited as evidence.
5. Questions name an owner and a blocking decision. An answered question stays
   in the JSON with its answer.
6. Markdown tables are stable: column order does not change between runs.
