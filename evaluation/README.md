# Evaluation runs

Archived logs and artifacts from live runs of the test-fix agent. All traces and
console output are redacted by the agent; `.env` files and API keys are never
included. `node_modules`, installed dependencies, and task fixtures are excluded.

## `portfolio-run-20261225/` — latest version, default chain then pinned resume

See `portfolio-run-20261225/REPORT.md` for full issue status and limitations.

- Default five-model chain: exit `1` after `738.8s`; GLM and both Gemma
  endpoints returned `429`, FLINT hit its `449s` share of the 900s budget, and
  LFM returned an invalid generated test.
- Resumed with `--model recursive/flint-v1.1:free`: exit `0` in `610.9s`
  (`1349.7s` total active time), generated
  `src/app/comp/Header/page.test.jsx`, `0` repairs, `18,979` tokens. Independent
  `npm test` passed `1/1`; no application source changed; `0` API-key leaks.
- Files: `REPORT.md`, `trace.jsonl`, `console-default-chain.txt`,
  `console-pinned-flint.txt`, `checkpoint.json`, `changes/`, `generated-test/`.

## `portfolio-run-20261223/` — current version, default model chain

Command:

```powershell
.\.venv\Scripts\python.exe agent.py --task tasks/Developer-Portfolio-20261223 `
  --bootstrap-tests --allow-install --generate-tests `
  --spec "The navigation displays links to the portfolio sections." --fix-generated
```

Result: exit `0` after `1155.7s` (bootstrap install `267.3s`, generation `852.0s`,
test run `35.0s`). GLM and both Gemma models failed transiently; FLINT generated
the tests. The generated test `src/app/comp/Header/page.test.js` passed 2/2 in an
independent `npm test`. No application source was modified. The original
`tasks/Developer-Portfolio` fixture remained untouched. 0 API-key leaks.

Files:

- `trace.jsonl` — structured event log (46 events)
- `console-output.txt` — human-readable console output
- `checkpoint.json` — final checkpoint state (`phase: complete`, 35,731 tokens)
- `changes/summary.json`, `changes/changes.patch` — change report
- `generated-test/` — generated test plus bootstrap config/setup

## `run5-20261220/` — previous version (commit `dc7158b`)

See `REPORT.md` for the full evaluation.

- `portfolio-pinned-flint/` — fresh portfolio with `--model recursive/flint-v1.1:free`:
  exit `0` in `729.0s`, 1 test, independent `npm test` passed 1/1.
- `portfolio-default-chain-timeout/` — fresh portfolio with the default chain:
  killed by the outer 1800s timeout after GLM hung for the full 900s deadline.
- `repair-increment/` — broken increment app repaired with the default chain:
  exit `0` in `24.4s`, independent `npm test` passed 1/1.
- `deadline-guard/` — 5s hard-deadline proof: exit `1` in `66.9s`, workspace
  unchanged, 0 leaks.
