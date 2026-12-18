# Test-fix agent

A small Python agent for fixing a failing Jest or Vitest test in a React or Next.js task. It copies the task into `runs/<task_id>/workspace`, runs the tests there, asks an OpenAI-compatible model for strict JSON edits, and retries up to three times. It does not use a browser, Docker, LangChain, or CrewAI.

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

The optional `--allow-install` flag permits `npm install` in the copied workspace when it has no `node_modules` directory. It is off by default. The agent does not install packages in the original task directory.

## Using OpenRouter

OpenRouter exposes an OpenAI-compatible API, so only the `.env` values change. `.env_example` can stay as-is; in your private `.env` set:

```dotenv
OPENAI_API_KEY=sk-or-v1-...your-openrouter-key...
OPENAI_BASE_URL=https://openrouter.ai/api/v1
MODEL=z-ai/glm-5.3:free
```

Use the exact model slug from <https://openrouter.ai/models>. The model must advertise `response_format` support (JSON-object output), since the agent requests strict JSON. Verified free options with JSON mode: `z-ai/glm-5.3:free` (primary), `google/gemma-4-31b-it:free` (backup), `google/gemma-4-26b-a4b-it:free`, and `nvidia/nemotron-3.5-super-vl:free`. Free variants are limited to about 20 requests/minute and 50 requests/day (1000/day after buying at least $10 in credits); the agent uses at most 3 model calls per run. Get a key at <https://openrouter.ai/keys>. Only the values in `.env` need to change; `ARC_OPENAI_API_MODE=chat_completions` stays the same.

## Add a task

Create a new directory under `tasks/` containing a `package.json` and your React or Next.js source and tests. Add a `test` script when possible; otherwise the agent looks for Vitest or Jest configuration and dependencies. Run it with `python agent.py --task tasks/<your_task_directory>`. The agent copies task files into the corresponding `runs/<task_id>/workspace` and never edits the original task directory. Existing copied workspaces are preserved; move or remove a prior run directory before rerunning that task.

## Safety limits

- At most three model repair attempts, with a 180-second command timeout and a 300-second model timeout.
- A 120,000-token combined input and output budget; the run stops if observed usage exceeds it.
- Model edits must target supplied files and replace an exact, unique text segment. Model edits and optional dependency installation happen only in the copied task workspace; the required JSONL trace is kept alongside it.
- `.env` files, lockfiles, `node_modules`, `.git`, and `.next` are excluded or protected. API keys are never included in prompts and are redacted from trace and console output.
- No automatic commit or push. The JSONL trace is written to `runs/<task_id>/trace.jsonl`.
