# Formal clarification questions: cdc_handshake

- **Overall:** **CLEAR**
- **Open:** 0 (blocking: 0)
- **Answered:** 0
- **Answers file:** `formal/spec/answers.json`

No open questions.

## How to answer

**The formal-sva agent must not self-answer or guess.** A human engineer or the spec/RTL generation skill should resolve these questions.

Write `formal/spec/answers.json`:

```json
{
  "schema_version": "1.0",
  "answers": {
    "Q-REQ-002-01": {
      "status": "answered",
      "answer": "The counter is free-running; no pause input exists.",
      "answered_by": "<human engineer name, or the spec/RTL generation skill id>",
      "question_sha256": "<question_sha256 of this question in questions.json>",
      "spec_sha256": "<sha256 from questions.json inputs.spec_sha256>",
      "answered_at": "2026-01-01T00:00:00+00:00"
    }
  }
}
```

An answer is accepted only with non-empty `answer`, an `answered_by` that is not the formal-sva agent, and the question's `question_sha256` (so a reworded or renumbered question is never silently re-answered). Answers tied to an old `spec_sha256` are treated as stale when the spec changes. Prefer fixing the spec itself; re-run extraction afterwards.
