---
name: retrospect-it
description: Analyse a closed ADLC evidence run and propose evidence-backed candidate lessons without changing policy, code, tests, CI, schemas, or skills.
---

# retrospect-it

Trust level: OBSERVE / PROPOSE ONLY.

Operate when a run enters the `learning` state, which makes retrospective the required next workflow action, or after a run was abandoned. Use the run whose manifest records a pending retrospective action (or abandonment). Read its raw evidence, structured events, failures, interventions, verification, and derived traceability before proposing lessons.

Identify evidence-backed patterns involving workflow failures, repeated manual interventions, missing verification, unnecessary complexity, quality-gate regressions, specification problems, or evidence-system problems. Distinguish product-specific lessons from reusable ADLC lessons, cite supporting run artifacts for every proposal, and deduplicate substantially similar proposals.

Create proposals only through `asf lesson create`. It is valid to propose no candidate lesson when the evidence does not justify one, but a pending retrospective remains visible until this skill completes and the run moves from `learning` to `closed`. Never directly modify `AGENTS.md`, skills, CI, tests, schemas, or application code, and never promote a lesson. Unsupported suggestions are omitted. Human approval is required before any candidate lesson changes the ADLC.

Also record the run's structured lessons for the learning loop (§15.6) with `asf retro record RUN --lessons FILE` (each lesson: failure, root cause, fix, and a suggested rule, test, eval or playbook), or `asf retro record RUN --none REASON`. `learning → closed` requires it.
