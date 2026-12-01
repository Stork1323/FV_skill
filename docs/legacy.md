# Legacy flow: requirements.md extraction + hand-written contract

The default flow is the spec analysis (`SKILL.md`, `prompts/analyze.md`): one
LLM-authored file, `formal/spec/spec_analysis.json`, from which every verification
target, its contract and its SVA are generated. This page describes the older
two-step flow. Use it only when the user asks for it, or for a project that already
has a hand-written `formal/schemas/formal_contract.json`.

| Step | Command / file | Notes |
|---|---|---|
| Scaffold | `fv.py init --legacy-extraction --top T --spec S --rtl R` | writes `formal/spec/requirements.md`; artifacts default to `"full"` |
| Extraction (LLM) | fill `formal/spec/requirements.md` per [prompts/extract.md](../prompts/extract.md) | one `### REQ-…` section per requirement, format below |
| Validate the extraction | `fv.py extract --design D` | writes `requirements.json` and the questions |
| Bundle | `fv.py prepare --design D` | interface, domains, requirement bundle (refused in an analysis project) |
| Contract (LLM) | write `formal/schemas/formal_contract.json` per [prompts/contract.md](../prompts/contract.md) | rules: [rules/20-contract.md](../rules/20-contract.md) |
| Validate / render | `fv.py validate --design D`, `fv.py render --design D`, `fv.py catalog --design D` | |
| Human review | `fv.py approve-sva --design D --reviewer NAME` | human only |
| Run / review / report | `fv.py run`, `fv.py review`, `fv.py report` | results under `formal/results/`, reports under `formal/reports/` |
| Ordered flow | `fv.py all --design D [--update-baseline]` | `rules -> extract -> contract -> render -> run -> review -> regress` |
| Regression | `fv.py regress --design D [--run] [--update]`, `--suite FILE` | baseline `formal/regression/baseline.json` |
| Rule files | `fv.py rules --design D [--check]` | copied into `formal/rules/` in full mode; a hand-edited copy fails the pipeline |

The Q3TUI adapter flow ([q3tui-integration.md](q3tui-integration.md)) uses this flow.

## Requirement extraction format

```markdown
### REQ-001 -- Reset value

- **Feature:** F01
- **Category:** reset
- **Statement:** While i_rst_n is low, q shall be 4'b0000.
- **Source:** L37
- **Evidence:** "While `i_rst_n` is low, `q` shall be `4'b0000`."
- **Clarity:** clear
- **Proposed property:** reset_value
- **Owner:** spec_agent
- **Blocking:** no
```

| Field | Values |
|---|---|
| `Source` | `L12` or `L12-L18`, counted in the spec Markdown named in the front matter (`spec:`) |
| `Clarity` | `clear`, `ambiguous`, `incomplete`, `conflicting`, `missing_info`, `untestable` |
| `Owner` | `spec_agent` (spec-generation skill), `spec_engineer`, `architecture_engineer`, `rtl_agent` (RTL-generation skill), `verification_engineer` |
| `Proposed property` | `always`, `next`, `response`, `stability`, `reset_value`, `cover`, `assume`, `static`, `unknown` |

A non-clear requirement must have `Question`, `Owner` and `Blocking`.

