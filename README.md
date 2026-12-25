# Test-fix agent

A Python agent for generating and fixing Jest or Vitest tests in React or Next.js tasks. It copies the task into `runs/<task_id>/workspace` and uses an OpenAI-compatible model for bounded edits. It does not use a browser, Docker, LangChain, or CrewAI.

## Environment setup (PowerShell, Windows)

This machine has no system Python; Python is managed with `uv` and installed into a project-local `.venv`. From the `test-fix-agent` directory:

```powershell
uv python install 3.12
uv venv --python 3.12 .venv
uv pip install --python .\.venv\Scripts\python.exe -r requirements.txt
Copy-Item .env_example .env
```

If you already have Python 3.11+ available (or install it from python.org), the equivalent classic setup is:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
Copy-Item .env_example .env
python -m pip install -r requirements.txt
```

Edit `.env` and replace the placeholder API key (`OPENAI_API_KEY`) and `MODEL`/`OPENAI_BASE_URL` with your provider's values. The agent loads `.env` from the project root and does not replace environment variables that are already set. Keep `.env` private; it is ignored by Git and is never sent to the model or written to the trace.

## Prepare and run the sample task

Install the sample's JavaScript dependencies (already done on this machine; Node 22 and npm 12 are required):

```powershell
cd tasks/task_001
npm install
cd ../..
```

Run the agent from the `test-fix-agent` directory:

```powershell
.\.venv\Scripts\python.exe agent.py --task tasks/task_001
```

(Inside an activated venv, `python agent.py --task tasks/task_001` works the same way.)

## Generate tests from intended behavior

### Set up a project that has no test runner

From the agent directory, run the following for a React or Next.js npm project.
Use a specification for one observable behavior.

```powershell
.\.venv\Scripts\python.exe agent.py --task tasks/Developer-Portfolio `
  --bootstrap-tests --allow-install --generate-tests `
  --spec "The navigation displays links to the portfolio sections." --fix-generated
```

Bootstrap adds pinned Vitest and React Testing Library dependencies, a Vitest
configuration and a setup file when no Jest or Vitest runner is detected. It
also completes a partial Vitest project (for example, `vitest` installed but no
config, setup or test script) and adds only a missing test script for an
existing Jest project. Existing runner configuration and existing test scripts
are preserved. Vitest aliases come from `jsconfig.json`/`tsconfig.json` path
mappings, and `test/setup.js` supplies common jsdom polyfills (`matchMedia`,
`scrollTo`, `scrollBy`, `scrollIntoView`, `requestAnimationFrame`,
`ResizeObserver`, `IntersectionObserver`). Every requested change is validated
before writing; a conflicting setup file aborts without leaving partial files.
All dependency installs use `npm install --ignore-scripts` by default, allowing
up to 10 minutes for installation. Use `--allow-install-scripts` together with
`--allow-install` only when a dependency needs a lifecycle build step. Some applications still
need additional mocks for Next.js, WebGL or external services. Those mocks are
best placed in the generated test with `vi.mock` or `jest.mock` after
project-specific review.

The original task stays unchanged. Each run saves its copied application under
`runs/<task_id>/workspace` and writes `runs/<task_id>/changes/summary.json` and
`changes.patch`. The summary lists added, removed and modified files and the
changed fields in package manifests. The patch contains text diffs where
available. Installed packages, environment files and databases are excluded.
Use `--resume` to continue the saved workspace. Use `--reset-run` to discard the
saved workspace and start over for that task. Resume checks that the source task
has not changed. Completed bootstrap and test generation phases are remembered,
model token usage and repair attempts are checkpointed, and a repair response
received before a stop can be applied without another model request.

For example, resume an interrupted generated test run with the same behavior
specification:

```powershell
.\.venv\Scripts\python.exe agent.py --task tasks/Developer-Portfolio `
  --resume --bootstrap-tests --allow-install --generate-tests `
  --spec "The navigation displays links to the portfolio sections." --fix-generated
```

When more than eight runnable unit test files are present, the runner uses
test file slices (eight files by default), verifies one slice at a time and
stores the current slice index. Files under `__tests__` directories are
included only when they are named as tests or declare tests, so setup and
helper modules do not enter the plan, and E2E spec directories are skipped. Use
`--slice-size` to choose a different group size. A slice that runs cleanly but
collects no tests is skipped only when it is a filtered slice with no pending
repair edits; a timed-out slice or a hard command/setup failure is recorded as
blocked and reruns on resume after you adjust the command timeout or resolve
the setup issue. An unfiltered suite that collects no tests is also blocked, as
is the final filtered slice when every slice has reported no tests; an
all-empty plan never reports success. Because the test plan is hashed into the
checkpoint, resuming a run created with a different test plan requires
`--reset-run`.

Each generation or repair stage has one finite wall-clock budget shared across
models and retry rounds. Within that budget, the first model receives a short
probe, the second receives a larger window, and remaining time is shared among
later fallbacks; a single-model chain receives the full budget. Repair model
requests share one `REPAIR_DEADLINE_SECONDS` budget across attempts in the test
loop, rather than receiving a fresh budget per attempt. Generation output is
capped at 32,000 tokens by default (the maximum), and `MODEL_MAX_OUTPUT_TOKENS`
can lower that starting cap (maximum 32,000). Repair requests start capped at
2,048 tokens, or at `MODEL_MAX_OUTPUT_TOKENS` when it is lower. A model that
hits its cap (`finish_reason` is `length`) is retried with a doubled cap while
retry rounds remain rather than being discarded immediately; with two retry
rounds, a repair cap can grow at most twice (2,048 to 4,096 to 8,192 by
default), and a generation cap already at 32,000 cannot grow further. If
responses still stop at the cap, reduce hidden reasoning so the JSON fits.
Test-file slices reduce the time spent in one command, although a slow
individual test can still hit its deadline. Resume avoids repeating completed
phases and passed slices.
Override `--max-attempts` (0 to 10) when a slice needs more repair attempts than
the configured default. If a slice had already used all its attempts, an
explicit `--resume` starts a fresh bounded repair cycle for that slice.

You can request explicit dependency changes in the copy using repeated
`--add-dependency NAME@VERSION` and `--remove-dependency NAME` options with
`--bootstrap-tests --allow-install`. Additions go into devDependencies and
require an exact version. Review the change report before applying any changes
to the original project.

Supply a specification describing what users should observe. The agent ranks
application source files by relevance to the specification (up to 12), includes
project metadata such as the detected runner, test command and path aliases,
and creates up to three new test files in the copied workspace. Generated test
files must use a discoverable `.test.js`, `.test.jsx`, `.test.ts`, `.test.tsx`
or `.spec.*` name and must import and use an existing application source file.
The agent then runs the suite.

```powershell
python agent.py --task tasks/task_001 --generate-tests --spec "Clicking Increment increases the count by one."
```

To also repair application code when the generated tests fail, add `--fix-generated`.

```powershell
python agent.py --task tasks/task_001 --generate-tests --spec "Clicking Increment increases the count by one." --fix-generated
```

Each run needs a fresh `runs/<task_id>/workspace`. Preserve or move the previous run before rerunning the same task. Install the task dependencies beforehand or explicitly pass `--allow-install`.

The repair mode only permits edits to selected application files. Existing and generated tests remain fixed, including their assertions. Repair ranks files from error-referenced paths and the import graph of failing tests, and keeps the end of the failure output where stack traces usually appear. If a repair run still fails after edits were applied, those application edits are rolled back so unvalidated changes are not left in the workspace; a stopped process keeps the disk-backed rollback copy for resume. Repairs that add test-library imports, test globals, or test-environment checks to application code are rejected. Generation rejects skipped or focused tests, obvious unconditional assertions, Testing Library helpers used without an import, JSX in `.js` tests, `toHaveAttribute` assertions on React event handlers, credentials, paths outside the workspace, undiscoverable test names, and test files that do not import or use an application-source binding. Review generated tests against the specification before relying on them. Static checks cannot guarantee that every assertion captures the intended behavior or that a source change is correct.

The optional `--allow-install` flag permits dependency installation in the
copied workspace when dependencies are missing or test bootstrap changes its
manifest. Lifecycle scripts are disabled by default; add
`--allow-install-scripts` only for dependencies that require them. The agent
does not install packages in the original task directory.

## Using OpenRouter

OpenRouter exposes an OpenAI-compatible API, so only the `.env` values change. `.env_example` can stay as-is; in your private `.env` set:

```dotenv
OPENAI_API_KEY=sk-or-v1-...your-openrouter-key...
OPENAI_BASE_URL=https://openrouter.ai/api/v1
MODEL=z-ai/glm-5.3:free
MODEL_FALLBACKS=google/gemma-4-31b-it:free,google/gemma-4-26b-a4b-it:free,recursive/flint-v1.1:free,liquid/lfm-3-1.7b:free
```

Transient model failures (connection errors, timeouts, 429, and 5xx responses)
are retried within the stage budget, with bounded backoff honoring `Retry-After`
(capped at 30 seconds per wait and 60 seconds total). A model that returns
empty content, invalid JSON, an invalid edit, or a generated test that fails
validation is skipped on later passes and the next fallback model is tried. A
response that stops at the output-token cap (`finish_reason` is `length`) is
retried with a doubled output cap when retry rounds remain; if generation
still stops, the error names `MODEL_MAX_OUTPUT_TOKENS`, while a repair cap
error reports the repair cap reached and the retry ceiling. The trace also
records content characters per output token so hidden reasoning is visible.
JSON wrapped in a Markdown fence or short prose is accepted, and paths use
normalized forward slashes. Authentication, bad-request, and model-not-found
errors are not retried or switched. When every model fails, the run stops with
a clear error and a trace.

Generation uses one `MODEL_DEADLINE_SECONDS` stage budget (default 900); repair
uses one `REPAIR_DEADLINE_SECONDS` stage budget (default 300, capped by the
generation value). The watchdog worker enforces attempt deadlines independently
of the SDK read timeout. When a model stalls, its probe expires and the agent
moves to the next model while keeping the full stage bounded. A `MODEL Still
waiting for ...` heartbeat is logged every 30 seconds. Models that fail
transiently twice within a run are deprioritized for five minutes; a model that
hits a hard deadline is remembered in `runs/.model-health.json` and tried last
for the next 30 minutes, so repeated runs do not keep paying for a hung
endpoint. A later success clears that record.

Optional per-run overrides (no `.env` edit needed):

```powershell
# Pin one working model for this run (ignores .env fallbacks and uses the full budget)
python agent.py --task tasks/task_001 --model recursive/flint-v1.1:free

# Give generation a longer hard cap (for example 20 minutes)
python agent.py --task tasks/Developer-Portfolio --model-deadline-seconds 1200

# Pin a model with an explicit fallback chain
python agent.py --task tasks/task_001 --model recursive/flint-v1.1:free `
  --fallback liquid/lfm-3-1.7b:free

# Replace the fallback list while keeping the configured primary model
python agent.py --task tasks/task_001 --fallback recursive/flint-v1.1:free --fallback liquid/lfm-3-1.7b:free
```

An explicit `--model` without `--fallback` replaces the `.env` fallback chain,
so the pinned endpoint receives the entire stage budget. Add one or more
`--fallback` options with `--model` when an explicit chain is wanted. A
multi-model chain divides the stage budget among its models, so a slow endpoint
can be reached too late or with too little time. The example five-model chain
at the default 900-second generation budget gives late fallbacks only a share
of the stage; for a slow endpoint such as FLINT, pin it with `--model` (and, for
a longer generation, raise `--model-deadline-seconds`) instead of relying on
the default chain.

Integer settings in `.env` are also validated with clear errors:
`MODEL_DEADLINE_SECONDS`, `REPAIR_DEADLINE_SECONDS`, `MODEL_TIMEOUT_SECONDS`,
`MODEL_MAX_OUTPUT_TOKENS`, `MAX_ATTEMPTS`, `COMMAND_TIMEOUT_SECONDS`, and
`MAX_TOTAL_TOKENS`.

For a fresh bootstrap + generation run, allow time for dependency installation
and up to the configured generation budget. To favor a known working endpoint,
pin it with `--model`.

Use the exact model slug from <https://openrouter.ai/models>. The model must advertise `response_format` support (JSON-object output), since the agent requests strict JSON. Verified free options with JSON mode: `z-ai/glm-5.3:free` (primary), `google/gemma-4-31b-it:free`, `google/gemma-4-26b-a4b-it:free`, and two smaller last-resort fallbacks, `recursive/flint-v1.1:free` and `liquid/lfm-3-1.7b:free` (verified live end-to-end, but slower). Free endpoints can also return transient `429` provider errors from overloaded shared pools; when every model fails, the run stops with a clear error and a trace. Free variants are limited to about 20 requests/minute and 50 requests/day (1000/day after buying at least $10 in credits); the agent uses at most 4 successful model responses per run (1 generation + up to 3 repairs). Get a key at <https://openrouter.ai/keys>. Only the values in `.env` need to change; `ARC_OPENAI_API_MODE=chat_completions` stays the same.

## Add a task

Create a new directory under `tasks/` containing a `package.json` and your React or Next.js source and tests. Add a `test` script when possible; otherwise the agent looks for Vitest or Jest configuration and dependencies. Run it with `python agent.py --task tasks/<your_task_directory>`. The agent copies task files into the corresponding `runs/<task_id>/workspace` and never edits the original task directory. Existing copied workspaces are preserved; move or remove a prior run directory before rerunning that task.

## Safety limits

- At most three model repair attempts and one generation request, with a 180-second test-command timeout, up to a 600-second dependency install timeout, a 300-second model read timeout, a 900-second generation-stage budget and a 300-second repair-stage budget shared across model repair requests in the test loop. Transient model errors follow the bounded retry and fallback policy above; total retry waiting is capped at 60 seconds per stage. The trace ends with a `SUMMARY` event giving the exit code, total active elapsed time across resumed segments (downtime excluded), and run ID.
- In repair mode, test files are supplied as read-only context; the model may edit only application source files, so test assertions and configuration remain unchanged.
- A 120,000-token combined input and output budget; the run stops if observed usage exceeds it.
- Model edits must target supplied files and replace an exact, unique text segment. Before accepting a repair, the agent rejects edits that try to satisfy tests by importing test libraries, assigning Testing Library helpers onto globals, or detecting Vitest/Jest environments in application code. Applied edits are rolled back if the run ultimately fails, and file line endings are preserved. A rollback backup from a slice already recorded as passing is discarded on resume rather than reverting validated edits. Model edits and optional dependency installation happen only in the copied task workspace; the required JSONL trace is kept alongside it. Up to 8 context files are sent for repair.
- Test commands are forced out of Vitest/Jest watch mode. Commands run without a shell, and a timed-out command has its entire child-process tree terminated. Console output replaces characters unsupported by the terminal encoding while the JSONL trace stays UTF-8.
- `.env` files, lockfiles, `node_modules`, `.git`, and `.next` are excluded or protected. API keys are never included in prompts and are redacted from trace and console output. Dependency lifecycle scripts remain disabled unless `--allow-install-scripts` is explicitly passed with `--allow-install`.
- No automatic commit or push. The JSONL trace is written to `runs/<task_id>/trace.jsonl`.
