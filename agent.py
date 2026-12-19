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
from typing import Any, Callable

from openai import APIConnectionError, APITimeoutError, OpenAI, OpenAIError
from pydantic import BaseModel, ConfigDict, Field

from config import AgentConfig, load_config
from bootstrap import bootstrap_tests, snapshot, write_changes
from logger import EventLogger, redact
from prompts import GENERATION_PROMPT, SYSTEM_PROMPT, build_generation_prompt, build_user_prompt
from tools import (SOURCE_SUFFIXES, apply_edits, create_test_files, is_test_path,
                   list_files, pick_relevant_files, read_file, run_command, run_tests)


class Edit(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    path: str
    old_text: str
    new_text: str


class ModelResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    analysis: str
    edits: list[Edit]
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)


class GeneratedFile(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    path: str
    content: str


class GenerationResponse(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)
    analysis: str
    files: list[GeneratedFile]


def _parse_generation_response(completion: Any, content: str) -> GenerationResponse:
    try:
        return GenerationResponse.model_validate(json.loads(content))
    except ValueError as exc:
        raise _InvalidCompletionError(
            f"Generation response does not match the required JSON schema: {exc}"
        ) from exc


def _parse_model_response(completion: Any, content: str) -> ModelResponse:
    try:
        return ModelResponse.model_validate(json.loads(content))
    except ValueError as exc:
        raise _InvalidCompletionError(
            f"Repair response does not match the required JSON schema: {exc}"
        ) from exc


def _application_file(path: str) -> bool:
    name = Path(path).name.lower()
    return (Path(path).suffix.lower() in SOURCE_SUFFIXES and not is_test_path(path)
            and not any(marker in name for marker in (".config.", ".setup.", "setup."))
            and not name.startswith(("test", "mock", "setup"))
            and not any(part.lower() in {"scripts", "config", "__mocks__", "fixtures", "__fixtures__"} for part in Path(path).parts[:-1]))


_TRANSIENT_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}
_MODEL_RETRY_DELAYS = (5.0, 15.0)
_MIN_INSTALL_TIMEOUT_SECONDS = 600
_MAX_RETRY_AFTER_SECONDS = 30.0
_MAX_TOTAL_RETRY_SECONDS = 60.0


class ModelUnavailableError(RuntimeError):
    """Every configured model failed."""


class _EmptyCompletionError(RuntimeError):
    """The provider returned no usable completion content."""


class _InvalidCompletionError(RuntimeError):
    """The provider returned content that did not match the required JSON schema."""


def _is_transient_model_error(exc: Exception) -> bool:
    if isinstance(exc, (APIConnectionError, APITimeoutError)):
        return True
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and status in _TRANSIENT_STATUS_CODES


def _retry_delay(exc: Exception, fallback: float) -> float:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if headers is not None:
        value = headers.get("retry-after")
        if value:
            try:
                return min(max(float(value), 0.0), _MAX_RETRY_AFTER_SECONDS)
            except ValueError:
                pass
    return fallback


def _create_completion(
    client: OpenAI,
    config: AgentConfig,
    logger: EventLogger,
    messages: list[dict[str, str]],
    stage: str,
    parse: Callable[[Any, str], Any],
    attempt: int | None = None,
) -> tuple[Any, Any, int, str]:
    """Call the model, retrying transient failures and switching to fallback models."""
    started = time.monotonic()
    models = (config.model, *config.model_fallbacks)
    slept = 0.0
    unusable: set[str] = set()
    last_error: Exception | None = None
    for round_index in range(len(_MODEL_RETRY_DELAYS) + 1):
        tried = False
        for model in models:
            if model in unusable:
                continue
            tried = True
            try:
                completion = client.chat.completions.create(
                    model=model,
                    messages=messages,
                    response_format={"type": "json_object"},
                    temperature=0,
                    timeout=config.model_timeout_seconds,
                )
                choices = getattr(completion, "choices", None)
                content = getattr(getattr(choices[0], "message", None), "content", None) if choices else None
                if not isinstance(content, str) or not content.strip():
                    raise _EmptyCompletionError(f"{model} returned no completion content")
                parsed = parse(completion, content)
                duration_ms = int((time.monotonic() - started) * 1000)
                served_model = str(getattr(completion, "model", None) or model)
                return parsed, completion, duration_ms, served_model
            except (OpenAIError, _EmptyCompletionError, _InvalidCompletionError) as exc:
                if isinstance(exc, OpenAIError) and not _is_transient_model_error(exc):
                    raise
                last_error = exc
                transient = _is_transient_model_error(exc)
                if not transient:
                    # A temperature-0 model that returned invalid JSON/empty content
                    # would likely repeat it on another round; skip it next time.
                    unusable.add(model)
                logger.log(
                    "RETRY",
                    f"{stage} request to {model} "
                    f"{'failed transiently' if transient else 'returned unusable output'}",
                    attempt=attempt,
                    error=str(exc),
                )
        if not tried or round_index >= len(_MODEL_RETRY_DELAYS):
            break
        remaining = sum(model not in unusable for model in models)
        if remaining == 0:
            break
        base_delay = _MODEL_RETRY_DELAYS[round_index]
        delay = (
            _retry_delay(last_error, base_delay)
            if isinstance(last_error, OpenAIError) and _is_transient_model_error(last_error)
            else base_delay
        )
        if slept + delay > _MAX_TOTAL_RETRY_SECONDS:
            break
        slept += delay
        logger.log(
            "RETRY",
            f"{stage} failed for every remaining model; retrying "
            f"{remaining} model(s) in {delay:.0f}s "
            f"(round {round_index + 1}/{len(_MODEL_RETRY_DELAYS)})",
            attempt=attempt,
            error=str(last_error),
        )
        time.sleep(delay)
    raise ModelUnavailableError(
        f"All configured models failed for {stage.lower()} ({', '.join(models)}). "
        f"Last error: {last_error}"
    ) from last_error


def _generate(client: OpenAI, config: AgentConfig, workspace: Path, spec: str,
              logger: EventLogger) -> int:
    paths = list_files(workspace, limit=1000)
    sources = [p for p in paths if _application_file(p)][:12]
    if not sources:
        raise ValueError("No application source files found for generation")
    candidates = {p: str(redact(read_file(workspace, p), (config.api_key,))) for p in sources}
    existing = [p for p in paths if is_test_path(p)]
    response, completion, duration_ms, served_model = _create_completion(
        client,
        config,
        logger,
        stage="Generation",
        parse=_parse_generation_response,
        messages=[{"role": "system", "content": GENERATION_PROMPT},
                  {"role": "user", "content": build_generation_prompt(
                      str(redact(spec, (config.api_key,))), candidates, existing[:100])}],
    )
    inputs, outputs, cached = _usage_counts(completion)
    logger.log("MODEL", f"Received generated tests from {served_model}", duration_ms=duration_ms,
               input_tokens=inputs, output_tokens=outputs, cached_tokens=cached)
    if inputs + outputs > config.max_total_tokens:
        raise ValueError("Generation exceeded the token budget")
    if not response.files:
        raise ValueError("Model could not generate tests from the supplied specification")
    logger.log("GENERATE", str(redact(response.analysis, (config.api_key,))))
    files = [file.model_dump() for file in response.files]
    # Do not allow credentials echoed by the model into files.
    if config.api_key and any(config.api_key in file["content"] for file in files):
        raise ValueError("Generated content contains a credential")
    written = create_test_files(workspace, files)
    preview = "\n\n".join(
        f"--- /dev/null\n+++ b/{file['path']}\n"
        + "\n".join("+" + line for line in file["content"].splitlines())
        for file in files
    )
    logger.log(
        "DIFF",
        "Generated test files (truncated to 12000 characters):\n" + preview[:12000],
        changed_files=written,
    )
    logger.log("GENERATE", "Created new test files", changed_files=written)
    return inputs + outputs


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
        if not _application_file(edit.path):
            raise ValueError(f"Model proposed an edit outside application source: {edit.path}")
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
    logger: EventLogger,
    attempt: int,
) -> tuple[ModelResponse, tuple[int, int, int], int, str]:
    prompt = build_user_prompt(task_description, failure, candidates)
    parsed, completion, duration_ms, served_model = _create_completion(
        client,
        config,
        logger,
        stage="Repair",
        attempt=attempt,
        parse=_parse_model_response,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
    )
    return parsed, _usage_counts(completion), duration_ms, served_model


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
    result = run_command(command, workspace, max(timeout, _MIN_INSTALL_TIMEOUT_SECONDS), env=command_env)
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
    if (args.add_dependency or args.remove_dependency) and not args.bootstrap_tests:
        print("Dependency changes require --bootstrap-tests.", file=sys.stderr)
        return 2
    if args.generate_tests and not (args.spec and args.spec.strip()):
        print("--generate-tests requires --spec with intended behavior.", file=sys.stderr)
        return 2
    if args.fix_generated and not args.generate_tests:
        print("--fix-generated requires --generate-tests.", file=sys.stderr)
        return 2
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
    before = snapshot(workspace)
    try:
        return _run_workspace(args, config, workspace, logger)
    finally:
        try:
            write_changes(workspace, run_dir / "changes", before, (config.api_key,))
            logger.log("CHANGES", "Change report saved alongside the workspace")
        except OSError as exc:
            logger.log("FAILED", "Could not write change report", error=str(exc))


def _run_workspace(args: argparse.Namespace, config: AgentConfig, workspace: Path,
                   logger: EventLogger) -> int:
    if args.bootstrap_tests:
        try:
            changed = bootstrap_tests(workspace, args.add_dependency, args.remove_dependency)
            if changed:
                logger.log("BOOTSTRAP", "Prepared test configuration and dependency changes")
                if not args.allow_install:
                    logger.log("FAILED", "Use --allow-install to install the changed dependencies")
                    return 1
                command = "npm install --ignore-scripts"
                result = run_command(command, workspace,
                                     max(config.command_timeout_seconds, _MIN_INSTALL_TIMEOUT_SECONDS),
                                     env=_task_command_env(config))
                if result["exit_code"]:
                    logger.log("FAILED", "Test setup installation failed", command=command,
                               exit_code=result["exit_code"],
                               error=_failure_text(result, (config.api_key,))[-4000:])
                    return 1
                logger.log("BOOTSTRAP", "Installed test dependencies", command=command,
                           exit_code=0, duration_ms=result["duration_ms"])
        except (ValueError, OSError) as exc:
            logger.log("FAILED", "Test bootstrap failed", error=str(exc))
            return 1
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
    if args.generate_tests:
        try:
            if not (workspace / "node_modules").is_dir():
                raise ValueError("Install the task's test dependencies first or explicitly use --allow-install")
            tokens_used = _generate(client, config, workspace, args.spec, logger)
            task_description = "Fix application code to satisfy the specified behavior: " + str(redact(args.spec, (config.api_key,)))
        except Exception as exc:
            logger.log("FAILED", "Test generation failed", error=str(exc))
            return 1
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
        if args.generate_tests and not args.fix_generated:
            logger.log("FAILED", "Generated or existing tests failed; review the trace and application behavior",
                       attempt=attempt, error=last_failure[-4000:])
            return 1
        if attempt == config.max_attempts:
            break

        candidates = pick_relevant_files(workspace, last_failure, max_files=6, max_chars_each=8000)
        candidates = {
            path: str(redact(content, (config.api_key,)))
            for path, content in candidates.items()
        }
        if not any(_application_file(path) for path in candidates):
            logger.log("FAILED", "No relevant application source files were available", attempt=attempt + 1)
            return 1

        try:
            response, usage, model_duration, served_model = _request_edit(
                client, config, task_description, last_failure, candidates,
                logger=logger, attempt=attempt + 1,
            )
            input_tokens, output_tokens, cached_tokens = usage
            tokens_used += input_tokens + output_tokens
            logger.log(
                "MODEL",
                f"Received model response from {served_model} "
                f"({tokens_used}/{config.max_total_tokens} tokens used)",
                attempt=attempt + 1,
                duration_ms=model_duration,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
            )
            if tokens_used >= config.max_total_tokens:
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
            if isinstance(exc, ModelUnavailableError):
                message = "Model request failed for every configured model"
            elif isinstance(exc, OpenAIError):
                message = "Model request failed (check OPENAI_API_KEY, OPENAI_BASE_URL, and MODEL)"
            else:
                message = "Model response or edit could not be safely applied"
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
    parser.add_argument("--generate-tests", action="store_true", help="Create new tests from the supplied specification")
    parser.add_argument("--spec", help="Intended behavior for generated tests")
    parser.add_argument("--fix-generated", action="store_true", help="Repair application code after generating tests")
    parser.add_argument("--bootstrap-tests", action="store_true", help="Set up missing Vitest infrastructure in the copy")
    parser.add_argument("--add-dependency", action="append", default=[], metavar="NAME@VERSION",
                        help="Add an exactly versioned dev dependency in the copy; requires --bootstrap-tests")
    parser.add_argument("--remove-dependency", action="append", default=[], metavar="NAME",
                        help="Remove a dependency from the copy; requires --bootstrap-tests")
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
