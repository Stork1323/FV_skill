# Regression rules

1. The baseline is committed with the analysis: one file per verification target,
   `formal/regression/<target>.json` (legacy flow: `formal/regression/baseline.json`).
2. The first passing ordered run creates it: `fv.py all --update-baseline`
   (or `fv.py regress --update` after a passing run).
3. Later runs compare property, requirement and feature statuses. A weaker
   status on an `error`-severity property is blocking. `VACUOUS_PASS` is weaker
   than `BMC_PASS`.
4. A change of effective depth, backend, engine or property semantics is
   reported as `CHANGED`, never `UNCHANGED`.
5. Informational regressions (covers, optional items) are `WARN`.
6. The baseline is not updated after a failing run, a failing comparison, a
   review with errors, or a missing/bypassed SVA approval, unless an explicit
   documented flag (`--force`, `--allow-review-errors`) is given.
7. Suite mode compares several designs with one exit code and applies the same
   approval gate.
