# Portfolio live run — 2026-12-25

This evaluation records a fresh portfolio run after the pin, output-cap,
truncation, rollback, test-classification, runnable-plan, repair-budget,
elapsed-time, prompt, and all-empty-slice changes.

## Fixture

`tasks/Developer-Portfolio-20261225` was copied from the original fixture
(52 source/config files, excluding `.git`). The copy was byte-for-byte
identical to the original before the run, and neither the original nor the new
task fixture was modified by the agent. Only the copied workspace under
`runs/Developer-Portfolio-20261225/workspace` was changed.

## Commands and results

### 1. Default five-model chain (failed)

```powershell
.\.venv\Scripts\python.exe agent.py --task tasks/Developer-Portfolio-20261225 `
  --bootstrap-tests --allow-install --generate-tests `
  --spec "The navigation displays links to the portfolio sections." --fix-generated
```

- Exit code: `1`
- Active time: `738.8s`
- Bootstrap and dependency installation succeeded.
- `z-ai/glm-5.3:free`, `google/gemma-4-31b-it:free`, and
  `google/gemma-4-26b-a4b-it:free` returned HTTP `429` across retries.
- `recursive/flint-v1.1:free` received a `449s` share of the shared 900s
  generation budget and hit its hard deadline.
- `liquid/lfm-3-1.7b:free` returned a generated test that was rejected because
  it did not import an existing application source file.
- Final error: `All configured models failed for generation ... Last error:
  Error code: 429 - Provider returned error`.
- The run was checkpointed at `phase: bootstrapped` with generation still
  incomplete.

### 2. Pinned FLINT resume (succeeded)

```powershell
.\.venv\Scripts\python.exe agent.py --task tasks/Developer-Portfolio-20261225 `
  --resume --allow-install --generate-tests `
  --spec "The navigation displays links to the portfolio sections." --fix-generated `
  --model recursive/flint-v1.1:free
```

- Exit code: `0`
- This segment: `610.9s`
- Total active time for the run (both segments): `1349.7s`
- The explicit `--model` override dropped the inherited `.env` fallbacks and
  gave FLINT the full 900s generation budget.
- FLINT produced `1,197` content characters from `11,342` output tokens
  (`0.11` chars/token, `finish_reason=stop`), showing substantial hidden
  reasoning within the `32,000`-token generation cap.
- Generated test: `src/app/comp/Header/page.test.jsx`.
- Agent test run: passed.
- Repair attempts: `0`.
- Tokens recorded in the checkpoint: `18,979`.
- No application source files were modified.
- `npm test` was rerun independently in the copied workspace: `1` test file
  passed, `1` test passed (Vitest `3.2.4`).

## Artifacts

- `trace.jsonl` — structured event log for both segments
- `console-default-chain.txt` — default-chain console output
- `console-pinned-flint.txt` — pinned resume console output
- `checkpoint.json` — final checkpoint (`phase: complete`)
- `changes/summary.json`, `changes/changes.patch` — copied-workspace changes
- `generated-test/` — generated test, Vitest config, and setup file

API-key leak check across the trace and both console logs: `0`.

## Issue status

### Verified live in this run

| Improvement | Evidence |
| --- | --- |
| Explicit `--model` pin semantics | Pinned run used only FLINT with the full `900s` budget; inherited fallbacks were removed. |
| Generation cap raised to `32,000` | FLINT completed an `11,342`-output-token response that would have exceeded the older `4,096` cap. |
| Output-usage visibility | Trace logged content chars per output token and `finish_reason`. |
| Explicit jest-dom import prompt | Generated test imports `@testing-library/jest-dom/vitest` directly. |
| Checkpointed resume after failure | The bootstrapped workspace was reused without reinstalling or re-bootstrapping. |
| Cumulative active-time accounting | Summary/checkpoint reported `738.8s + 610.9s = 1349.7s`; downtime between segments was excluded. |
| Secret redaction | `0` API-key occurrences in trace and console artifacts. |

### Covered by offline tests, not exercised by this live run

The portfolio already rendered the requested navigation links, so the generated
test passed first time and no repair was attempted. These paths were validated
only by the in-tree offline `unittest` suite (42 tests, all passing):

- application-edit validation and rollback on failed repair,
- crash-safe resume of pending repair edits and stale-backup discard,
- repair-stage budget shared across model requests only,
- repair truncation retries and cap hints,
- runner/setup versus application failure classification,
- runnable test plan excluding helper/setup modules and E2E directories,
- empty filtered slice handling and all-empty-plan blocking.

### Still limited or partly resolved

1. **Default free-model chain remains unreliable.** Three free endpoints
   returned `429`, and the default chain gives late FLINT only a fraction of
   the 900s generation budget. The working operational path is to pin a known
   endpoint with `--model` (optionally raising `--model-deadline-seconds`).
   The default chain behavior itself was documented rather than changed.
2. **Live repair validation is incomplete.** Repair/rollback behavior passes
   offline tests, but this portfolio run required `0` repairs. A live run with a
   genuinely failing test is still needed to exercise repair end to end.
3. **Repair cap ceiling is bounded.** Repair requests start at `2,048` tokens
   and can double only across two retry rounds (`2,048 -> 4,096 -> 8,192` for
   the default configuration). If a model still stops at the cap, the fix is to
   reduce hidden reasoning; `REPAIR_DEADLINE_SECONDS` does not raise that cap.
4. **Crashed segments are undercounted.** Only completed segments are persisted
   to `active_seconds`; a hard process crash during a segment loses that
   segment's elapsed time from the final total.
5. **Free-endpoint latency and availability are external constraints.** FLINT
   still required about ten minutes of wall time and may be rate-limited or
   unavailable; the agent cannot guarantee provider capacity.
