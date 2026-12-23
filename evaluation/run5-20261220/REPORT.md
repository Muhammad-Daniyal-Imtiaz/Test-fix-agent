# Run 5 evaluation — hard deadline, model health, overrides (2026-12-20)

## Verdict

The timeout and model-handling changes work. The hard deadline is enforced
against real provider calls, the model chain no longer duplicates a pinned
primary, repair now completes quickly again (GLM 5.3 recovered and answered in
6 s), and fresh portfolio generation succeeds end to end when a working model is
pinned. One free-tier limitation was exposed and partially corrected: a hung
primary can consume the entire 900 s generation deadline, which is longer than
a typical external command timeout can absorb. That is described below along
with what was changed and what remains.

## Scenarios

| # | Scenario | Exit | Result |
|---|----------|------|--------|
| 1 | Live hard-deadline proof: repair fixture with `--model recursive/flint-v1.1:free --model-deadline-seconds 5` | 1 | Pass (bounded refusal) |
| 2 | Repair broken increment app with the default chain (no overrides) | 0 | Pass |
| 3a | Fresh portfolio with default chain | 143 (outer timeout) | Issue found; agent deadline fired correctly |
| 3b | Fresh portfolio with `--model recursive/flint-v1.1:free` | 0 | Pass |

All live runs used the working tree code at the time of the run. Scenarios 1
and 2 were run before the final persistence/repair-deadline edits; scenario 3b
was run with those edits in place. All offline harnesses were re-run after the
final edits and passed.

### Scenario 1 — live hard-deadline proof

- Fixture: temporary copy of `tasks/task_001`, archived at
  `fixtures/test5-deadline-guard`.
- Run directory: `runs/test5-deadline-guard/`.
- Chain: `recursive/flint-v1.1:free, google/gemma-4-31b-it:free,
  google/gemma-4-26b-a4b-it:free, liquid/lfm-3-1.7b:free` (hard deadline 5 s).
  The pinned model is no longer duplicated.
- FLINT and LFM were each cut at their 5 s hard deadline
  (`RETRY ... exceeded its hard deadline`); both Gemmas failed transiently with
  429; the bounded retry rounds ran with 5 s and 15 s waits.
- Run ended with exit `1` after 66.9 s (75.9 s wall for the whole invocation),
  with an actionable failure message. The workspace `App.jsx` was byte-identical
  to the fixture, change report `[]`, and 0 API-key leaks in the trace.

### Scenario 2 — repair with default chain

- Fixture: temporary copy of `tasks/task_001`, archived at
  `fixtures/test5-repair-increment`.
- Run directory: `runs/test5-repair-increment/`.
- Chain logged without duplicates: `z-ai/glm-5.3:free,
  google/gemma-4-31b-it:free, google/gemma-4-26b-a4b-it:free,
  recursive/flint-v1.1:free, liquid/lfm-3-1.7b:free`.
- GLM 5.3 answered in about 6 s (free tier had recovered) with the minimal fix
  `setCount(count)` -> `setCount(count + 1)` in `src/App.jsx`.
- Agent exit `0` after 24.4 s; independent `npm test` passed **1/1**. Change
  report: only `src/App.jsx` modified. Original `tasks/task_001` untouched
  (fixture copy SHA-256 matches original). 0 API-key leaks.

### Scenario 3a — fresh portfolio, default chain (issue found)

- Fixture: temporary copy of `tasks/Developer-Portfolio`, archived at
  `fixtures/test5-portfolio`.
- Run directory: `runs/test5-portfolio-timeout-20261220/` (killed by the outer
  1800 s shell timeout); trace also saved at
  `portfolio-fresh/timeout-attempt-trace.jsonl`.
- Bootstrap prepared config and installed dependencies in 208.5 s.
- `z-ai/glm-5.3:free` returned no completion for the full 900 s hard deadline.
  The agent cut it at 900 s exactly and logged
  `Generation request to z-ai/glm-5.3:free exceeded its hard deadline`
  (30 heartbeat events were emitted during the wait).
- Both Gemmas failed transiently; FLINT was then still generating when the
  outer 1800 s shell timeout killed the process at ~660 s into its wait.
- The workspace was left with the bootstrap changes only; no generated test and
  no application edits. The original fixture remained pristine.

This confirms the deadline works, and exposes a real limitation: a hung primary
can consume 15 minutes before the first fallback starts.

### Scenario 3b — fresh portfolio with FLINT pinned (pass)

- Same fixture, fresh copy, run with `--model recursive/flint-v1.1:free`.
- Run directory: `runs/test5-portfolio/`.
- Chain: FLINT primary, Gemmas and LFM fallbacks; generation deadline 900 s,
  repair deadline 300 s.
- Bootstrap installed pinned Vitest/jsdom/Testing Library dependencies in
  213.6 s. FLINT returned generated tests after 510.3 s (17 heartbeat events).
- Generated `src/app/comp/Header/page.test.jsx`:
  - imports `render`, `screen` from `@testing-library/react` and the real
    `Header` from `./page`;
  - renders `<Header />` in JSX (`.jsx` extension matches the JSX usage);
  - asserts the `navigation` landmark and all five section buttons.
- Agent tests passed; independent `npm test` in the workspace passed **1/1**.
- Change report contains only `package.json`, `package-lock.json`,
  `test/setup.js`, `vitest.config.mjs`, and the generated test. No application
  source was modified.
- Original fixture remained pristine (no `node_modules`, config, or generated
  test). 0 API-key leaks. `SUMMARY`: exit `0` after 729.0 s.

## Issues found during run 5 and what was done

1. **`--model` could duplicate a model already in `MODEL_FALLBACKS`**
   (seen in the previous live run's chain listing). Fixed in `_apply_overrides`:
   the primary is always removed from the fallback list. Verified in scenarios
   1–3 chain logs.

2. **Misleading failure message.** The `FAILED` line always mentioned
   increasing `MODEL_DEADLINE_SECONDS`, even when the final error was a 429.
   Now the hint depends on whether the last error was a deadline error.

3. **A hung primary can consume the whole 900 s generation deadline**
   (scenario 3a). Two corrections were added and verified offline:
   - deadline hits are persisted to `runs/.model-health.json` for 30 minutes, so
     a model that hung is tried last in the next run (cleared on a later
     success), and the trace logs `Recently unresponsive models will be tried
     last: ...`;
   - repair requests use a separate `REPAIR_DEADLINE_SECONDS` cap (default
     300 s) instead of the 900 s generation value;
   - README now recommends an outer timeout of at least 45 minutes for fresh
     free-tier runs, or pinning the working model with `--model`.

   Note: scenario 3a ran before the persistence change, so the persisted record
   was not exercised live; the persistence logic is covered by
   `test_deadline_and_health.py`. The very first run against a newly hung model
   can still spend up to its generation deadline (900 s) before switching.

4. **Generated test imports `@testing-library/jest-dom` implicitly.**
   In scenario 3b the generated test uses `toBeInTheDocument()` without an
   explicit `@testing-library/jest-dom` import; it passes because bootstrap's
   `test/setup.js` imports jest-dom. This is consistent with the bootstrap
   setup, not a failure, but a test file is less portable if moved outside that
   workspace. No change made.

## Remaining limitations / proposed next steps

- **First-run hang cost.** With the default chain, a dead primary can still
  cost up to 900 s before the first fallback starts. The cleanest fixes are
  either streaming responses with a time-to-first-content stall guard (e.g.
  abort after 180–300 s with no content), or hedged requests that start the
  next model in parallel after a shorter delay. Both need careful testing
  against free-tier providers and were not attempted in this round.
- **Free-tier reliability** remains external: GLM 5.3 went from a 900 s hang
  (scenario 3a) to a 6 s success (scenario 2) within the same session, and the
  Gemmas still return 429s.

## Offline checks (after final edits)

- `test_deadline_and_health.py` — **ALL DEADLINE/HEALTH CHECKS PASSED**
  (11 checks including persistence and stage deadlines)
- `test_retry_logic.py` — **all retry/fallback checks passed**
- `verify_bootstrap.py` — **ALL CHECKS PASSED**
- `verify_improvements.py` — **ALL IMPROVEMENT CHECKS PASSED**
- `verify_real_vitest.py` — **REAL VITEST CHECKS PASSED**

## Artifacts

- `deadline-guard/`: trace and change summary for scenario 1.
- `repair-increment/`: trace, change summary/patch, fixed `App.jsx`.
- `portfolio-fresh/`: final trace, summary, patch, generated test, and the
  scenario 3a timeout-attempt trace.
- `fixtures/`: archived copies of the three temporary fixture tasks.
- Run workspaces with installed dependencies remain under `runs/test5-*`.
