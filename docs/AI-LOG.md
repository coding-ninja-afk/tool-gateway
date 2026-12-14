# AI log

Fill this in as you go, not at the end. Short entries are fine.

We're not counting how often you used AI. We want to see that you checked its work.

---

## Entry 1

**What I asked for**

I let it go through the README.md and briefs and present the understanding just make sure if it aligns with what I am thinking and then initial scaffolding of the project on top of API and Design document.


**What it got wrong**

It generated Dockerfile copied existing Python files, and .dockerignore excluded future SQL files.

**How I caught it**

During quick code review after change.

**What I changed**

Use COPY .. with default exclusion, so new modules and SQL files are included automatically.

## Entry 2

**What I asked for**

Implement tool registry, permissions, input validation and basic tool invocation with tests.

**What it got wrong**

- Error helper parameter collision caused 500 instead of 504.
- Schema validation errors exposed raw input values.
- Some tests only checked HTTP status codes.

**How I caught it**

The timeout issue was caught during Codex's test run. I identified the validation disclosure and incomplete assertions during code review.

**What I changed**

Instructed againt to fix the parameter collision, sanitized validation errors and added regression tests.

## Entry 3

**What I asked for**

Implement persistent rate limiting and idempotency with concurrency and restart tests.

**What it got wrong**

No issues found.

**How I caught it**

n/a

**What I changed**

Accepted JSONB equality instead of a separate request hash. No code corrections needed.

## Entry 4

**What I asked for**

Implement retries and crash recovery with actual process-crash tests.

**What it got wrong**

Non-idempotent 5xx responses were marked failed despite uncertain outcomes.

**How I caught it**

Reviewed retry and failure handling.

**What I changed**

Mark ambiguous 5xx outcomes as unknown without retrying. Added a regression test.

## Entry 5

**What I asked for**

Implement tamper-evident audit logging and verification.

**What it got wrong**

No issues found.

## Entry 6

**What I asked for**

Implement concurrency limits and circuit breakers.

**What it got wrong**

Half-open probe handling and admission rollback could incorrectly affect breaker state.

**How I caught it**

Codex's initial review and my review of slot lifecycle.

**What I changed**

Separated downstream outcomes from slot cleanup and added regression tests.

---

## Decisions I made myself

- Used a fixed rate-limit window and single-worker concurrency controls to keep the architecture simple.
- Chose conservative unknown outcomes instead of unsafe retries.
