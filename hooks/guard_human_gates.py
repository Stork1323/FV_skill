#!/usr/bin/env python3
"""Claude Code PreToolUse hook: keep the formal-sva human gates human.

Blocks an AI agent from
* running ``fv.py approve-sva`` (except ``--print-digest``),
* writing/editing the human-owned decision files: ``formal/spec/answers.json``,
  ``formal/spec/sva_approval.json``, ``formal/spec/spec_sva_waivers.json`` and
  ``formal/signoff_exceptions.json``,
* setting ``FV_ALLOW_MISSING_SVA_APPROVAL`` outside the skill's own tests.

Install (project or user settings.json), see SKILL.md "Human gates":

    {"hooks": {"PreToolUse": [{"matcher": "Bash|Write|Edit|MultiEdit|NotebookEdit",
      "hooks": [{"type": "command",
                 "command": "python3 <skill>/hooks/guard_human_gates.py"}]}]}}

Exit code 2 blocks the tool call and shows the reason to the agent.
"""

from __future__ import annotations

import json
import re
import sys

PROTECTED = (
    r"formal/spec/answers\.json$",
    r"formal/spec/sva_approval\.json$",
    r"formal/spec/spec_sva_waivers\.json$",
    r"formal/signoff_exceptions\.json$",
)


def _block(reason: str) -> int:
    print(f"formal-sva human gate: {reason}", file=sys.stderr)
    return 2


def main() -> int:
    try:
        event = json.load(sys.stdin)
    except Exception:
        return 0
    tool = str(event.get("tool_name") or "")
    data = event.get("tool_input") or {}
    if tool == "Bash":
        cmd = str(data.get("command") or "")
        if re.search(r"\bapprove-sva\b", cmd) and "--print-digest" not in cmd:
            return _block("approve-sva records a HUMAN review of the generated SVA. Ask the "
                          "user to review formal/reports/sva_catalog.md and run it themselves.")
        if "FV_ALLOW_MISSING_SVA_APPROVAL" in cmd and "unittest" not in cmd:
            return _block("the SVA approval bypass is for the skill's own tests only.")
        for pat in PROTECTED:
            name = pat.rstrip("$").replace("\\", "")
            if re.search(r"(>|tee\s|cp\s|mv\s|sed\s+-i)[^;&|]*" + re.escape(name.split("/")[-1]), cmd):
                return _block(f"{name.split('/')[-1]} is a human decision file; report the "
                              "item in the handoff instead of writing it.")
        return 0
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        path = str(data.get("file_path") or data.get("notebook_path") or "").replace("\\", "/")
        for pat in PROTECTED:
            if re.search(pat, path):
                return _block(f"{path} is owned by a human engineer or the spec/RTL skill. "
                              "formal-sva must report ambiguity (formal/reports/handoff.md), "
                              "not answer, approve or waive it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
