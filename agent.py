"""CLI entry point for the minimal test-fix agent."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any

from openai import OpenAI, OpenAIError
from pydantic import BaseModel, ConfigDict, Field

from config import AgentConfig, load_config
from logger import EventLogger, redact
from prompts import SYSTEM_PROMPT, build_user_prompt
from tools import apply_edits, pick_relevant_files, run_command, run_tests


class Edit(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    old_text: str
    new_text: str


class ModelResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    analysis: str
    edits: list[Edit]
    confidence: float = Field(ge=0.0, le=1.0)


def _task_source(project_root: Path, task_arg: str) -> tuple[Path, str]:
    tasks_root = (project_root / "tasks").resolve()
    supplied = Path(task_arg)
    source = (project_root / supplied).resolve() if not supplied.is_absolute() else supplied.resolve()
    try:
        source.relative_to(tasks_root)
    except ValueError as exc:
        raise ValueError("--task must point to a directory inside the project's tasks/ folder") from exc
    if source.parent != tasks_root:
        raise ValueError("--task must name a task directory directly under tasks/")
    if not source.is_dir():
        raise ValueError(f"Task directory does not exist: {source}")
    task_id = source.name
    if not task_id or task_id in {".", ".."}:
        raise ValueError("Task directory must have a simple directory name")
    return source, task_id


def _reject_symlinks(source: Path) -> None:
    for path in source.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"Task contains a symlink, which is not copied: {path.relative_to(source)}")


def _copy_workspace(source: Path, run_dir: Path) -> Path:
    _reject_symlinks(source)
    destination = run_dir / "workspace"
    if destination.exists():
        raise FileExistsError(
            f"Copied workspace already exists: {destination}. Preserve or remove that run before starting again."
        )

    source_resolved = source.resolve()

    def ignore(directory: str, names: list[str]) -> set[str]:
        directory_path = Path(directory).resolve()
        if "node_modules" in directory_path.parts:
            # Installed packages keep real code in folders such as dist/ and
            # must be copied intact or their entry points stop resolving.
            return set()
        omitted = {".git"}
        if directory_path == source_resolved:
            omitted |= {".next", "dist", "coverage", "out"}
        return {name for name in names if name in omitted or name.lower().startswith(".env")}

    shutil.copytree(source, destination, ignore=ignore)
    return destination


def _failure_text(result: dict[str, Any], secrets: tuple[str, ...] = ()) -> str:
    combined = "\n".join(
        part for part in (str(result.get("stdout", "")), str(result.get("stderr", ""))) if part
    )
    # Dotenv output is never useful test context and must not enter prompts or traces.
    safe_lines = [
        line
        for line in combined.splitlines()
        if not re.match(r"^\s*(?:export\s+)?[A-Za-z_][A-Za-z0-9_]*\s*=", line)
    ]
    return str(redact("\n".join(safe_lines), secrets))[-12000:]


def _task_command_env(config: AgentConfig) -> dict[str, str]:
    blocked = set(config.dotenv_keys) | {"OPENAI_API_KEY"}
    command_env = {key: value for key, value in os.environ.items() if key not in blocked}
    # Keep npx from offering to fetch an undeclared/missing package during test discovery.
    command_env["npm_config_yes"] = "false"
    return command_env


def _diff_preview(root: Path, edits: list[Edit]) -> str:
    staged: dict[str, str] = {}
    for edit in edits:
        if edit.path not in staged:
            staged[edit.path] = (root / edit.path).read_text(encoding="utf-8", errors="replace")
        current = staged[edit.path]
        if current.count(edit.old_text) != 1:
            raise ValueError(
                f"Model edit for {edit.path} is not based on an exact unique provided substring"
            )
        staged[edit.path] = current.replace(edit.old_text, edit.new_text, 1)

    chunks: list[str] = []
    for rel_path, new_content in staged.items():
        old_content = (root / rel_path).read_text(encoding="utf-8", errors="replace")
        chunks.extend(
            difflib.unified_diff(
                old_content.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"a/{rel_path}",
                tofile=f"b/{rel_path}",
            )
        )
    preview = "".join(chunks)
    return preview[:12000] + ("\n[diff truncated]" if len(preview) > 12000 else "")


def _validate_against_context(response: ModelResponse, candidates: dict[str, str]) -> None:
    if len(response.edits) > 20:
        raise ValueError("Model response contains too many edits")
    for edit in response.edits:
        source = candidates.get(edit.path)
        if source is None:
            raise ValueError(f"Model proposed a file that was not supplied: {edit.path}")
        if not edit.old_text or source.count(edit.old_text) != 1:
            raise ValueError(
                f"old_text for {edit.path} must be a non-empty unique substring of supplied content"
            )


def _usage_counts(response: Any) -> tuple[int, int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0, 0
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    prompt_details = getattr(usage, "prompt_tokens_details", None)
    cached_tokens = int(getattr(prompt_details, "cached_tokens", 0) or 0)
    return input_tokens, output_tokens, cached_tokens


def _request_edit(
    client: OpenAI,
    config: AgentConfig,
    task_description: str,
    failure: str,
    candidates: dict[str, str],
) -> tuple[ModelResponse, tuple[int, int, int], int]:
    prompt = build_user_prompt(task_description, failure, candidates)
    started = time.monotonic()
    completion = client.chat.completions.create(
        model=config.model,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        response_format={"type": "json_object"},
        temperature=0,
        timeout=config.model_timeout_seconds,
    )
    duration_ms = int((time.monotonic() - started) * 1000)
    content = completion.choices[0].message.content
    if not content:
        raise ValueError("Model returned an empty response")
    parsed = ModelResponse.model_validate(json.loads(content))
    return parsed, _usage_counts(completion), duration_ms


def _maybe_install(
    workspace: Path,
    allow_install: bool,
    timeout: int,
    logger: EventLogger,
    command_env: dict[str, str],
    secrets: tuple[str, ...],
) -> bool:
    package_path = workspace / "package.json"
    if not allow_install or not package_path.is_file() or (workspace / "node_modules").exists():
        return True
    command = "npm install"
    logger.log("INSTALL", "Installing task dependencies because --allow-install was set", command=command)
    result = run_command(command, workspace, timeout, env=command_env)
    combined = _failure_text(result, secrets)
    logger.log(
        "INSTALL",
        "Dependency installation completed" if result["exit_code"] == 0 else "Dependency installation failed",
        command=command,
        exit_code=result["exit_code"],
        duration_ms=result["duration_ms"],
        error=combined[-4000:] if result["exit_code"] else None,
    )
    return result["exit_code"] == 0


def run_agent(args: argparse.Namespace) -> int:
    try:
        config = load_config()
        source, task_id = _task_source(config.workspace_root, args.task)
    except (ValueError, OSError) as exc:
        print(f"Configuration error: {redact(str(exc))}", file=sys.stderr)
        return 2

    run_dir = config.workspace_root / "runs" / task_id
    trace_path = run_dir / "trace.jsonl"
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        workspace = _copy_workspace(source, run_dir)
    except (OSError, ValueError) as exc:
        logger = EventLogger(trace_path, secrets=(config.api_key,))
        logger.log("FAILED", "Could not create copied workspace", error=str(exc))
        return 1

    logger = EventLogger(trace_path, secrets=(config.api_key,))
    try:
        client = OpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            timeout=config.model_timeout_seconds,
            max_retries=0,
        )
    except Exception as exc:
        logger.log("FAILED", "Could not initialize model client", error=str(exc))
        return 1

    command_env = _task_command_env(config)
    if not _maybe_install(
        workspace,
        args.allow_install,
        config.command_timeout_seconds,
        logger,
        command_env,
        (config.api_key,),
    ):
        logger.log("FAILED", "Task dependency installation failed")
        return 1

    task_description = args.description or "Fix the failing frontend unit or component test."
    tokens_used = 0
    last_failure = "Tests have not run."

    for attempt in range(config.max_attempts + 1):
        result = run_tests(workspace, config.command_timeout_seconds, env=command_env)
        last_failure = _failure_text(result, (config.api_key,))
        logger.log(
            "TEST",
            "Tests passed" if result["exit_code"] == 0 else "Tests failed",
            attempt=attempt,
            command=result["command"],
            exit_code=result["exit_code"],
            duration_ms=result["duration_ms"],
            error=None if result["exit_code"] == 0 else last_failure[-4000:],
        )
        if result["exit_code"] == 0:
            logger.log("SUCCESS", "Task tests pass", attempt=attempt)
            return 0
        if attempt == config.max_attempts:
            break

        candidates = pick_relevant_files(workspace, last_failure, max_files=6, max_chars_each=8000)
        candidates = {
            path: str(redact(content, (config.api_key,)))
            for path, content in candidates.items()
        }
        if not candidates:
            logger.log("FAILED", "No relevant source or test files were available", attempt=attempt + 1)
            return 1

        try:
            response, usage, model_duration = _request_edit(
                client, config, task_description, last_failure, candidates
            )
            input_tokens, output_tokens, cached_tokens = usage
            tokens_used += input_tokens + output_tokens
            logger.log(
                "MODEL",
                f"Received model response ({tokens_used}/{config.max_total_tokens} tokens used)",
                attempt=attempt + 1,
                duration_ms=model_duration,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
            )
            if tokens_used > config.max_total_tokens:
                logger.log(
                    "FAILED",
                    "Total token budget was exceeded after the model response",
                    attempt=attempt + 1,
                    error=f"Used {tokens_used} tokens; cap is {config.max_total_tokens}.",
                )
                return 1
            _validate_against_context(response, candidates)
            logger.log("ANALYSIS", response.analysis, attempt=attempt + 1)
            if not response.edits:
                logger.log("FAILED", "Model found no safe edit", attempt=attempt + 1)
                return 1

            edit_dicts = [edit.model_dump() for edit in response.edits]
            diff = _diff_preview(workspace, response.edits)
            changed_paths = [edit.path for edit in response.edits]
            logger.log(
                "DIFF",
                "Proposed diff (truncated to 12000 characters):\n" + diff,
                attempt=attempt + 1,
                changed_files=changed_paths,
            )
            written = apply_edits(workspace, edit_dicts)
            logger.log(
                "EDIT",
                "Applied validated exact-text edits",
                attempt=attempt + 1,
                changed_files=written,
            )
        except Exception as exc:
            message = (
                "Model request failed (check OPENAI_API_KEY, OPENAI_BASE_URL, and MODEL)"
                if isinstance(exc, OpenAIError)
                else "Model response or edit could not be safely applied"
            )
            logger.log(
                "FAILED",
                message,
                attempt=attempt + 1,
                error=str(exc),
            )
            return 1

    logger.log("FAILED", "Maximum repair attempts reached", error=last_failure[-4000:])
    return 1


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fix a failing frontend test in a copied task workspace.")
    parser.add_argument("--task", required=True, help="Task directory under tasks/ (for example tasks/task_001)")
    parser.add_argument("--description", help="One-line description of the intended fix")
    parser.add_argument(
        "--allow-install",
        action="store_true",
        help="Allow npm install in the copied workspace when node_modules is absent",
    )
    return parser.parse_args()


if __name__ == "__main__":
    try:
        raise SystemExit(run_agent(parse_args()))
    except KeyboardInterrupt:
        print(
            "\nInterrupted by user. The partial run remains in runs/<task_id>; "
            "remove that directory before rerunning.",
            file=sys.stderr,
        )
        raise SystemExit(130)
