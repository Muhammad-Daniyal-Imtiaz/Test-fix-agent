"""CLI entry point for the minimal test-fix agent."""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from openai import APIConnectionError, APITimeoutError, OpenAI, OpenAIError
from pydantic import BaseModel, ConfigDict, Field

from config import (
    AgentConfig,
    DEFAULT_MAX_OUTPUT_TOKENS,
    MAX_OUTPUT_TOKENS_LIMIT,
    load_config,
)
from bootstrap import bootstrap_tests, snapshot, write_changes
from checkpoint import RunCheckpoint
from logger import EventLogger, redact
from prompts import GENERATION_PROMPT, SYSTEM_PROMPT, build_generation_prompt, build_user_prompt
from tools import (apply_edits, create_test_files, is_application_source, is_test_path,
                   list_files, pick_relevant_files, project_summary, read_file, run_command,
                   run_tests, runnable_test_files, select_generation_files, validate_test_files,
                   _validate_edit_path)


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)


def _extract_json_object(text: str) -> str | None:
    """Return the first balanced JSON object, ignoring braces inside strings."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def _load_json_object(content: str) -> dict[str, Any]:
    """Parse JSON, tolerating Markdown fences or short prose around one object."""
    text = content.lstrip("\ufeff").strip()
    candidates = [text]
    candidates.extend(match.group(1).strip() for match in _FENCE_RE.finditer(text))
    embedded = _extract_json_object(text)
    if embedded:
        candidates.append(embedded)
    last_error: Exception | None = None
    for candidate in candidates:
        if not candidate:
            continue
        try:
            data = json.loads(candidate)
        except ValueError as exc:
            last_error = exc
            continue
        if isinstance(data, dict):
            return data
        last_error = ValueError("JSON root must be an object")
    raise ValueError(f"Response is not a JSON object: {last_error}")


def _clean_model_path(path: str) -> str:
    cleaned = path.strip().replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned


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
        response = GenerationResponse.model_validate(_load_json_object(content))
    except ValueError as exc:
        raise _InvalidCompletionError(
            f"Generation response does not match the required JSON schema: {exc}"
        ) from exc
    for file in response.files:
        file.path = _clean_model_path(file.path)
    return response


def _parse_model_response(completion: Any, content: str) -> ModelResponse:
    try:
        response = ModelResponse.model_validate(_load_json_object(content))
    except ValueError as exc:
        raise _InvalidCompletionError(
            f"Repair response does not match the required JSON schema: {exc}"
        ) from exc
    for edit in response.edits:
        edit.path = _clean_model_path(edit.path)
    return response


_TRANSIENT_STATUS_CODES = {408, 409, 429, 500, 502, 503, 504}
_MODEL_RETRY_DELAYS = (5.0, 15.0)
_MIN_INSTALL_TIMEOUT_SECONDS = 600
_MAX_RETRY_AFTER_SECONDS = 30.0
_MAX_TOTAL_RETRY_SECONDS = 60.0
_HEARTBEAT_SECONDS = 30.0
_MODEL_COOLDOWN_SECONDS = 300.0
_MODEL_FAILURE_THRESHOLD = 2
_DEADLINE_COOLDOWN_SECONDS = 1800.0
_RUNNER_MISSING_RE = tuple(re.compile(pattern) for pattern in (
    r"cannot find (?:package|module|preset) ['\"]?(?:vitest|jest|@vitest/[^'\"\s]+|@jest/[^'\"\s]+)",
    r"(?:^|[\s(])(?:sh|bash|dash|zsh)(?::\s*\d+)?:\s*(?:vitest|jest|npx):\s+not found",
    r"['\"]?(?:vitest|jest)['\"]?\s+is not recognized as an internal",
    r"\bcould not determine executable to run\b",
))
# Hard setup failures mean the command or suite could not start at all, so no
# application edit can fix them and slicing does not make them app failures.
_SUITE_SETUP_RE = tuple(re.compile(pattern) for pattern in (
    r"missing script:? ['\"]?test",
    r"failed to (?:load|parse|resolve) (?:the )?(?:vitest|jest)? ?config",
    r"\bstartup error\b",
))
# "Executed normally and collected nothing" is only a planning outcome for a
# filtered slice; for an unfiltered suite it means the setup is wrong.
_EMPTY_SUITE_RE = tuple(re.compile(pattern) for pattern in (
    r"\bno test files? found\b",
    r"\bno tests? found\b",
    r"\b0 tests? (?:found|ran|run|collected|executed)\b",
))
_REPAIR_OUTPUT_CAP = 2048

_TEST_LIBRARY_IMPORT_RE = re.compile(
    r"""(?:from\s+|require\s*\(\s*|import\s*)['"](?:@testing-library(?:/[^'"]*)?|vitest(?:/[^'"]*)?|@vitest/[^'"]*|jest(?:/[^'"]*)?|@jest/[^'"]*|jsdom(?:/[^'"]*)?)['"]"""
)
_TEST_GLOBAL_ASSIGNMENT_RE = re.compile(
    r"\b(?:global|globalThis|window)\s*\.\s*(?:screen|render|fireEvent|cleanup|expect|test|describe|it|beforeEach|afterEach|jest|vi)\s*=(?!=)"
)
_TEST_ENV_DETECTION_RE = re.compile(
    r"\bprocess\.env\.(?:VITEST|JEST_WORKER_ID)\b"
    r"|\bprocess\.env\.NODE_ENV\s*===?\s*['\"]test['\"]"
    r"|['\"]test['\"]\s*===?\s*process\.env\.NODE_ENV\b"
    r"|\bimport\.meta\.vitest\b"
    r"|\bimport\.meta\.env\.MODE\s*===?\s*['\"]test['\"]"
)


def _introduced_test_only_code(old_text: str, new_text: str) -> str | None:
    """Identify new edits that make application code depend on a test environment."""
    for label, pattern in (
        ("a test-library import or require", _TEST_LIBRARY_IMPORT_RE),
        ("a test global assignment", _TEST_GLOBAL_ASSIGNMENT_RE),
        ("test-environment detection", _TEST_ENV_DETECTION_RE),
    ):
        if pattern.search(new_text) and not pattern.search(old_text):
            return label
    return None


class ModelUnavailableError(RuntimeError):
    """Every configured model failed."""


class _EmptyCompletionError(RuntimeError):
    """The provider returned no usable completion content."""


class _InvalidCompletionError(RuntimeError):
    """The provider returned content that failed schema or semantic validation."""


class _ModelDeadlineError(RuntimeError):
    """A model request exceeded its hard wall-clock deadline."""


class _TruncatedCompletionError(RuntimeError):
    """The provider stopped at the requested output-token cap."""


class _ResumeStateError(ValueError):
    """Saved phase state cannot be resumed safely with this invocation."""


class _ModelHealth:
    """Remember failing or hanging models across stages and recent runs."""

    def __init__(
        self,
        threshold: int = _MODEL_FAILURE_THRESHOLD,
        cooldown_seconds: float = _MODEL_COOLDOWN_SECONDS,
        deadline_cooldown_seconds: float = _DEADLINE_COOLDOWN_SECONDS,
        store: Path | None = None,
    ) -> None:
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self.deadline_cooldown_seconds = deadline_cooldown_seconds
        self.store = store
        self._failures: dict[str, int] = {}
        self._cooling_until: dict[str, float] = {}
        self._load_persisted()

    def _read_store(self) -> dict[str, float]:
        if self.store is None:
            return {}
        try:
            data = json.loads(self.store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        now = time.time()
        return {
            str(model): float(expires)
            for model, expires in data.items()
            if isinstance(expires, (int, float)) and float(expires) > now
        }

    def _write_store(self, data: dict[str, float]) -> None:
        if self.store is None:
            return
        try:
            self.store.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.store.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
            temporary.replace(self.store)
        except OSError:
            pass

    def _load_persisted(self) -> None:
        data = self._read_store()
        now_wall = time.time()
        now_monotonic = time.monotonic()
        for model, expires in data.items():
            remaining = expires - now_wall
            if remaining > 0:
                self._cooling_until[model] = now_monotonic + remaining

    def record_failure(self, model: str, *, deadline: bool = False) -> None:
        count = self._failures.get(model, 0) + 1
        self._failures[model] = count
        if deadline:
            # A model that hangs once is likely to hang again soon; remember it
            # across runs so the next run tries healthier models first.
            self._cooling_until[model] = time.monotonic() + self.deadline_cooldown_seconds
            data = self._read_store()
            data[model] = time.time() + self.deadline_cooldown_seconds
            self._write_store(data)
        elif count >= self.threshold:
            self._cooling_until[model] = time.monotonic() + self.cooldown_seconds

    def record_success(self, model: str) -> None:
        self._failures.pop(model, None)
        self._cooling_until.pop(model, None)
        if self.store is not None:
            data = self._read_store()
            if data.pop(model, None) is not None:
                self._write_store(data)

    def cooling(self, models: tuple[str, ...]) -> tuple[str, ...]:
        now = time.monotonic()
        return tuple(m for m in models if self._cooling_until.get(m, 0.0) > now)

    def order(self, models: tuple[str, ...]) -> tuple[str, ...]:
        """Keep healthy models first while still allowing cooled models to recover."""
        now = time.monotonic()
        healthy = [m for m in models if self._cooling_until.get(m, 0.0) <= now]
        cooling = [m for m in models if self._cooling_until.get(m, 0.0) > now]
        return tuple(healthy + cooling)


def _stage_deadline(config: AgentConfig, stage: str) -> float:
    """Generation may legitimately be slow; repair responses should be quick."""
    deadline = float(config.model_deadline_seconds)
    if stage != "Generation":
        deadline = min(deadline, float(config.repair_deadline_seconds))
    return max(deadline, 1.0)


_ATTEMPT_FRACTIONS = (0.15, 0.35)
_MIN_ATTEMPT_SECONDS = 60.0


def _attempt_deadline(budget: float, elapsed: float, index: int, others_left: int) -> float:
    remaining = budget - elapsed
    if remaining <= 0:
        return 0.0
    if index == 0:
        cap = budget * _ATTEMPT_FRACTIONS[0]
    elif index == 1:
        cap = budget * _ATTEMPT_FRACTIONS[1]
    else:
        # Share the remaining stage budget among the remaining fallbacks.
        # The last model receives all remaining time, so a single configured
        # model is never penalized by the probe ramp.
        cap = remaining / (others_left + 1)
    if others_left <= 0:
        return remaining
    cap = max(_MIN_ATTEMPT_SECONDS, cap)
    return max(min(cap, remaining), 0.0)


def _call_with_deadline(
    call: Callable[[], Any],
    deadline_seconds: float,
    label: str,
    logger: EventLogger,
    attempt: int | None = None,
) -> Any:
    """Run a blocking provider call with a hard wall-clock cap.

    The OpenAI SDK's timeout is a per-read timeout, so a slow trickle of tokens
    can outlive it. A daemon worker thread plus a hard deadline guarantees the
    caller is never blocked past ``deadline_seconds``.
    """
    outcome: dict[str, Any] = {}

    def run() -> None:
        try:
            outcome["value"] = call()
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            outcome["error"] = exc

    worker = threading.Thread(target=run, name="model-request", daemon=True)
    started = time.monotonic()
    worker.start()
    next_heartbeat = _HEARTBEAT_SECONDS
    while worker.is_alive():
        elapsed = time.monotonic() - started
        remaining = deadline_seconds - elapsed
        if remaining <= 0:
            raise _ModelDeadlineError(
                f"{label} exceeded the {deadline_seconds:.0f}s hard deadline"
            )
        step = max(min(remaining, next_heartbeat - elapsed), 0.05)
        worker.join(step)
        elapsed = time.monotonic() - started
        if worker.is_alive() and elapsed >= next_heartbeat:
            logger.log(
                "MODEL",
                f"Still waiting for {label} after {elapsed:.0f}s "
                f"(hard deadline {deadline_seconds:.0f}s)",
                attempt=attempt,
            )
            next_heartbeat += _HEARTBEAT_SECONDS
    if "error" in outcome:
        raise outcome["error"]
    return outcome.get("value")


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
    health: _ModelHealth | None = None,
    budget_seconds: float | None = None,
) -> tuple[Any, Any, int, str]:
    """Call the model, retrying transient failures and switching to fallback models."""
    started = time.monotonic()
    models = (config.model, *config.model_fallbacks)
    if health is not None:
        models = health.order(models)
    deadline = (
        float(budget_seconds)
        if budget_seconds is not None
        else _stage_deadline(config, stage)
    )
    deadline = max(deadline, 1.0)
    configured_output_cap = int(
        getattr(config, "max_output_tokens", DEFAULT_MAX_OUTPUT_TOKENS)
    )
    configured_output_cap = min(
        max(configured_output_cap, 1), MAX_OUTPUT_TOKENS_LIMIT
    )
    output_cap = (
        configured_output_cap
        if stage == "Generation"
        else min(configured_output_cap, _REPAIR_OUTPUT_CAP)
    )
    logger.log(
        "MODEL",
        f"{stage} stage budget {deadline:.0f}s, output cap {output_cap} tokens, order: "
        + ", ".join(models),
        attempt=attempt,
    )
    slept = 0.0
    unusable: set[str] = set()
    model_cap: dict[str, int] = {}
    last_error: Exception | None = None
    last_truncated_cap: int | None = None
    for round_index in range(len(_MODEL_RETRY_DELAYS) + 1):
        tried = False
        exhausted = False
        for index, model in enumerate(models):
            if model in unusable:
                continue
            others_left = sum(other not in unusable for other in models[index + 1:])
            attempt_deadline = _attempt_deadline(deadline, time.monotonic() - started, index, others_left)
            if attempt_deadline <= 0:
                exhausted = True
                break
            cap = model_cap.get(model, output_cap)
            tried = True
            logger.log(
                "MODEL",
                f"Requesting {stage.lower()} from {model} (attempt deadline {attempt_deadline:.0f}s of {deadline:.0f}s stage budget; output cap {cap} tokens)",
                attempt=attempt,
            )
            try:
                completion = _call_with_deadline(
                    lambda chosen=model, chosen_cap=cap: client.chat.completions.create(
                        model=chosen,
                        messages=messages,
                        response_format={"type": "json_object"},
                        temperature=0,
                        max_tokens=chosen_cap,
                        timeout=config.model_timeout_seconds,
                    ),
                    deadline_seconds=attempt_deadline,
                    label=f"{stage.lower()} request to {model}",
                    logger=logger,
                    attempt=attempt,
                )
                choices = getattr(completion, "choices", None)
                choice = choices[0] if choices else None
                finish_reason = getattr(choice, "finish_reason", None)
                content = getattr(getattr(choice, "message", None), "content", None)
                if finish_reason == "length":
                    raise _TruncatedCompletionError(
                        f"{model} stopped at the {cap}-token output cap"
                    )
                if not isinstance(content, str) or not content.strip():
                    raise _EmptyCompletionError(f"{model} returned no completion content")
                parsed = parse(completion, content)
                duration_ms = int((time.monotonic() - started) * 1000)
                served_model = str(getattr(completion, "model", None) or model)
                _, outputs, _ = _usage_counts(completion)
                if outputs:
                    # A very low ratio means the provider spends output tokens on
                    # content the caller never sees (hidden reasoning).
                    logger.log(
                        "MODEL",
                        f"{served_model} produced {len(content)} content chars from "
                        f"{outputs} output tokens "
                        f"({len(content) / outputs:.2f} chars/token, "
                        f"finish_reason={finish_reason})",
                        attempt=attempt,
                    )
                if health is not None:
                    health.record_success(model)
                return parsed, completion, duration_ms, served_model
            except (OpenAIError, _EmptyCompletionError, _InvalidCompletionError,
                    _ModelDeadlineError, _TruncatedCompletionError) as exc:
                if isinstance(exc, OpenAIError) and not _is_transient_model_error(exc):
                    raise
                last_error = exc
                deadline_hit = isinstance(exc, _ModelDeadlineError)
                truncated = isinstance(exc, _TruncatedCompletionError)
                transient = isinstance(exc, OpenAIError) and _is_transient_model_error(exc)
                current_cap = model_cap.get(model, output_cap)
                retried_at_cap = (
                    truncated
                    and current_cap < MAX_OUTPUT_TOKENS_LIMIT
                    and round_index < len(_MODEL_RETRY_DELAYS)
                )
                if retried_at_cap:
                    # Truncation is a cap problem, not a model defect: raise the
                    # cap instead of abandoning the model for the whole stage.
                    model_cap[model] = min(
                        current_cap * 2, MAX_OUTPUT_TOKENS_LIMIT
                    )
                elif not transient:
                    # A temperature-0 model that returned invalid JSON/empty content
                    # would likely repeat it on another round; skip it next time.
                    unusable.add(model)
                if truncated:
                    last_truncated_cap = current_cap
                if health is not None and (transient or deadline_hit):
                    health.record_failure(model, deadline=deadline_hit)
                if deadline_hit:
                    outcome = "exceeded its hard deadline"
                elif truncated and retried_at_cap:
                    outcome = (
                        f"hit the {current_cap}-token output cap; retrying at "
                        f"{model_cap[model]} tokens"
                    )
                elif truncated:
                    outcome = f"hit the {current_cap}-token output cap and cannot be retried"
                elif transient:
                    outcome = "failed transiently"
                else:
                    outcome = "returned unusable output"
                logger.log(
                    "RETRY",
                    f"{stage} request to {model} {outcome}",
                    attempt=attempt,
                    error=str(exc),
                )
        if exhausted or not tried or round_index >= len(_MODEL_RETRY_DELAYS):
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
        if slept + delay > _MAX_TOTAL_RETRY_SECONDS or time.monotonic() - started + delay >= deadline:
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
    if isinstance(last_error, _ModelDeadlineError):
        hint = f" The full {stage.lower()} stage is capped at {deadline:.0f}s."
    elif isinstance(last_error, _TruncatedCompletionError) and last_truncated_cap is not None:
        if last_truncated_cap >= MAX_OUTPUT_TOKENS_LIMIT:
            hint = (
                f" Output stopped at the {MAX_OUTPUT_TOKENS_LIMIT}-token cap, which "
                "is already the maximum; the model may be spending tokens on "
                "hidden reasoning."
            )
        elif stage == "Generation":
            hint = (
                f" Output stopped at the {last_truncated_cap}-token cap; raise "
                f"MODEL_MAX_OUTPUT_TOKENS up to {MAX_OUTPUT_TOKENS_LIMIT} or "
                "reduce hidden reasoning."
            )
        else:
            repair_ceiling = min(
                MAX_OUTPUT_TOKENS_LIMIT,
                output_cap * (2 ** len(_MODEL_RETRY_DELAYS)),
            )
            hint = (
                f" Output stopped at the {last_truncated_cap}-token repair cap. "
                f"Repair requests start at {output_cap} tokens and can double "
                f"only across {len(_MODEL_RETRY_DELAYS)} retry rounds "
                f"(ceiling {repair_ceiling}); reduce hidden reasoning so the "
                "JSON response fits."
            )
    else:
        hint = ""
    raise ModelUnavailableError(
        f"All configured models failed for {stage.lower()} ({', '.join(models)}). "
        f"Last error: {last_error}{hint}"
    ) from last_error


def _generate(client: OpenAI, config: AgentConfig, workspace: Path, spec: str,
              logger: EventLogger, health: _ModelHealth | None = None,
              checkpoint: RunCheckpoint | None = None) -> int:
    paths = list_files(workspace, limit=1000)
    sources = select_generation_files(workspace, spec, max_files=12)
    if not sources:
        raise ValueError("No application source files found for generation")
    candidates = {p: str(redact(read_file(workspace, p), (config.api_key,))) for p in sources}
    existing = [p for p in paths if is_test_path(p)]
    project = project_summary(workspace)

    def parse_generation(completion: Any, content: str) -> GenerationResponse:
        response = _parse_generation_response(completion, content)
        inputs, outputs, _ = _usage_counts(completion)
        if inputs + outputs > config.max_total_tokens:
            raise _InvalidCompletionError(
                f"Generation exceeded the token budget ({inputs + outputs} > {config.max_total_tokens})"
            )
        if not response.files:
            raise _InvalidCompletionError(
                "Model could not generate tests from the supplied specification"
            )
        files = [file.model_dump() for file in response.files]
        # Do not allow credentials echoed by the model into files.
        if config.api_key and any(config.api_key in file["content"] for file in files):
            raise _InvalidCompletionError("Generated content contains a credential")
        try:
            validate_test_files(workspace, files)
        except ValueError as exc:
            raise _InvalidCompletionError(f"Generated tests were rejected: {exc}") from exc
        return response

    response, completion, duration_ms, served_model = _create_completion(
        client,
        config,
        logger,
        stage="Generation",
        parse=parse_generation,
        messages=[{"role": "system", "content": GENERATION_PROMPT},
                  {"role": "user", "content": build_generation_prompt(
                      str(redact(spec, (config.api_key,))), candidates, existing[:100], project)}],
        health=health,
    )
    inputs, outputs, cached = _usage_counts(completion)
    used_tokens = inputs + outputs
    if checkpoint:
        checkpoint.update(phase="generation_response",
                          tokens_used=int(checkpoint.data.get("tokens_used", 0)) + used_tokens,
                          pending_generated_files=[file.model_dump() for file in response.files],
                          spec_fingerprint=hashlib.sha256(spec.encode()).hexdigest())
    logger.log("MODEL", f"Received generated tests from {served_model}", duration_ms=duration_ms,
               input_tokens=inputs, output_tokens=outputs, cached_tokens=cached)
    logger.log("GENERATE", str(redact(response.analysis, (config.api_key,))))
    files = [file.model_dump() for file in response.files]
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
    return used_tokens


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


def _classify_test_failure(
    result: dict[str, Any], output: str, *, plan_filtered: bool
) -> str:
    """Classify a failing test command as 'runner', 'empty', or 'app'.

    'runner' means the command or suite could not execute or is misconfigured,
    which no application edit can fix. 'empty' means a filtered slice executed
    and collected no tests, which is a planning outcome for that slice. Anything
    else is treated as an application failure the model may repair.
    """
    if result.get("exit_code") in {124, 126, 127}:
        return "runner"
    lowered = output.lower()
    if any(pattern.search(lowered) for pattern in _RUNNER_MISSING_RE):
        return "runner"
    if any(pattern.search(lowered) for pattern in _SUITE_SETUP_RE):
        return "runner"
    if any(pattern.search(lowered) for pattern in _EMPTY_SUITE_RE):
        return "empty" if plan_filtered else "runner"
    return "app"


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
        if not is_application_source(edit.path):
            raise ValueError(f"Model proposed an edit outside application source: {edit.path}")
        source = candidates.get(edit.path)
        if source is None:
            raise ValueError(f"Model proposed a file that was not supplied: {edit.path}")
        if not edit.old_text or source.count(edit.old_text) != 1:
            raise ValueError(
                f"old_text for {edit.path} must be a non-empty unique substring of supplied content"
            )
        shim = _introduced_test_only_code(edit.old_text, edit.new_text)
        if shim:
            raise ValueError(
                f"Edit for {edit.path} introduces {shim} into application source"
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
    project: dict[str, object] | None = None,
    health: _ModelHealth | None = None,
    budget_seconds: float | None = None,
) -> tuple[ModelResponse, tuple[int, int, int], int, str]:
    def parse_repair(completion: Any, content: str) -> ModelResponse:
        response = _parse_model_response(completion, content)
        try:
            _validate_against_context(response, candidates)
        except ValueError as exc:
            raise _InvalidCompletionError(f"Repair edits were rejected: {exc}") from exc
        return response

    prompt = build_user_prompt(task_description, failure, candidates, project)
    parsed, completion, duration_ms, served_model = _create_completion(
        client,
        config,
        logger,
        stage="Repair",
        attempt=attempt,
        parse=parse_repair,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        health=health,
        budget_seconds=budget_seconds,
    )
    return parsed, _usage_counts(completion), duration_ms, served_model


def _maybe_install(
    workspace: Path,
    allow_install: bool,
    timeout: int,
    logger: EventLogger,
    command_env: dict[str, str],
    secrets: tuple[str, ...],
    allow_scripts: bool = False,
) -> bool:
    package_path = workspace / "package.json"
    if not allow_install or not package_path.is_file() or (workspace / "node_modules").exists():
        return True
    command = "npm install" if allow_scripts else "npm install --ignore-scripts"
    logger.log(
        "INSTALL",
        "Installing task dependencies because --allow-install was set"
        + (" (lifecycle scripts explicitly enabled)" if allow_scripts else " (lifecycle scripts disabled)"),
        command=command,
    )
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


def _install_command(args: argparse.Namespace) -> str:
    return "npm install" if getattr(args, "allow_install_scripts", False) else "npm install --ignore-scripts"


def _apply_overrides(config: AgentConfig, args: argparse.Namespace) -> AgentConfig:
    """Apply per-run model overrides without editing .env."""
    explicit_model = (getattr(args, "model", None) or "").strip()
    model = explicit_model or config.model
    supplied_fallbacks = getattr(args, "fallback", None)
    if supplied_fallbacks:
        cleaned = tuple(
            name.strip() for name in supplied_fallbacks if name and name.strip()
        )
        fallbacks = cleaned
    elif explicit_model:
        # An explicit --model pin means "use this endpoint". Inheriting .env
        # fallbacks would demote the pinned model to a short probe window and
        # spend the stage budget on models the operator just replaced.
        fallbacks = ()
    else:
        fallbacks = config.model_fallbacks
    # Never repeat the primary model in the fallback chain.
    fallbacks = tuple(dict.fromkeys(name for name in fallbacks if name != model))
    deadline = config.model_deadline_seconds
    override_deadline = getattr(args, "model_deadline_seconds", None)
    if override_deadline is not None:
        if override_deadline < 1:
            raise ValueError("--model-deadline-seconds must be at least 1")
        deadline = override_deadline
    max_attempts = getattr(args, "max_attempts", None)
    if max_attempts is not None and not 0 <= max_attempts <= 10:
        raise ValueError("--max-attempts must be between 0 and 10")
    return replace(
        config,
        model=model,
        model_fallbacks=fallbacks,
        model_deadline_seconds=deadline,
        max_attempts=max_attempts if max_attempts is not None else config.max_attempts,
    )


def run_agent(args: argparse.Namespace) -> int:
    if (getattr(args, "add_dependency", []) or getattr(args, "remove_dependency", [])) and not getattr(args, "bootstrap_tests", False):
        print("Dependency changes require --bootstrap-tests.", file=sys.stderr)
        return 2
    if getattr(args, "generate_tests", False) and not (getattr(args, "spec", None) and args.spec.strip()):
        print("--generate-tests requires --spec with intended behavior.", file=sys.stderr)
        return 2
    if getattr(args, "fix_generated", False) and not getattr(args, "generate_tests", False):
        print("--fix-generated requires --generate-tests.", file=sys.stderr)
        return 2
    if getattr(args, "allow_install_scripts", False) and not getattr(args, "allow_install", False):
        print("--allow-install-scripts requires --allow-install.", file=sys.stderr)
        return 2
    try:
        config = _apply_overrides(load_config(), args)
        source, task_id = _task_source(config.workspace_root, args.task)
    except (ValueError, OSError) as exc:
        print(f"Configuration error: {redact(str(exc))}", file=sys.stderr)
        return 2

    if getattr(args, "resume", False) and getattr(args, "reset_run", False):
        print("Choose either --resume or --reset-run.", file=sys.stderr)
        return 2
    if not 1 <= getattr(args, "slice_size", 8) <= 100:
        print("--slice-size must be between 1 and 100.", file=sys.stderr)
        return 2
    run_dir = config.workspace_root / "runs" / task_id
    trace_path = run_dir / "trace.jsonl"
    try:
        run_dir.mkdir(parents=True, exist_ok=True)
        checkpoint_path = run_dir / "checkpoint.json"
        if getattr(args, "resume", False):
            if not (run_dir / "workspace").is_dir() or not checkpoint_path.is_file():
                raise ValueError("No resumable run found. Start without --resume.")
            workspace = run_dir / "workspace"
            checkpoint = RunCheckpoint.load(checkpoint_path, source)
            logger = EventLogger(trace_path, secrets=(config.api_key,))
            logger.log("RESUME", f"Continuing from saved phase: {checkpoint.data.get('phase')}")
        else:
            if getattr(args, "reset_run", False) and run_dir.exists():
                runs_root = (config.workspace_root / "runs").resolve()
                resolved_run = run_dir.resolve()
                if resolved_run.parent != runs_root or resolved_run == runs_root:
                    raise ValueError("Refusing to reset a run outside runs/<task_id>")
                shutil.rmtree(resolved_run)
                run_dir.mkdir(parents=True, exist_ok=True)
            workspace = _copy_workspace(source, run_dir)
            checkpoint = RunCheckpoint.create(checkpoint_path, source)
    except (OSError, ValueError) as exc:
        logger = EventLogger(trace_path, secrets=(config.api_key,))
        message = "Could not resume saved run" if getattr(args, "resume", False) else "Could not create copied workspace"
        logger.log("FAILED", message, error=str(exc))
        return 1

    logger = EventLogger(trace_path, secrets=(config.api_key,))
    before = snapshot(source)
    started = time.monotonic()
    exit_code = 1
    try:
        if getattr(args, "generate_tests", False) and not checkpoint.data.get("generation_requested"):
            checkpoint.update(generation_requested=True)
        exit_code = _run_workspace(args, config, workspace, logger, checkpoint)
        return exit_code
    except _ResumeStateError as exc:
        exit_code = 2
        logger.log(
            "FAILED",
            "Saved run state does not match this invocation; use --reset-run or restore the original options.",
            error=str(exc),
        )
        return exit_code
    except Exception as exc:
        logger.log("FAILED", "Unexpected error; inspect the checkpoint and trace before resuming", error=str(exc))
        return 1
    finally:
        try:
            write_changes(workspace, run_dir / "changes", before, (config.api_key,))
            logger.log("CHANGES", "Change report saved alongside the workspace")
        except OSError as exc:
            logger.log("FAILED", "Could not write change report", error=str(exc))
        elapsed = time.monotonic() - started
        try:
            previous_active = max(
                0.0, float(checkpoint.data.get("active_seconds", 0.0) or 0.0)
            )
        except (TypeError, ValueError):
            previous_active = 0.0
        try:
            checkpoint.update(active_seconds=previous_active + elapsed)
        except OSError as exc:
            logger.log(
                "FAILED",
                "Could not record active elapsed time in the checkpoint",
                error=str(exc),
            )
        total_elapsed = previous_active + elapsed
        logger.log(
            "SUMMARY",
            f"Run finished with exit code {exit_code} after {total_elapsed:.1f}s "
            f"({elapsed:.1f}s this segment; run {checkpoint.data.get('run_id', 'unknown')})",
            exit_code=exit_code,
            duration_ms=int(total_elapsed * 1000),
        )


class _RepairTransaction:
    """Persist original application files so failed resumed runs can roll back."""

    def __init__(self, workspace: Path, logger: EventLogger, backup_root: Path | None = None) -> None:
        self.workspace = workspace
        self.logger = logger
        self.backup_root = backup_root
        self.originals: dict[str, bytes] = {}
        self.succeeded = False

    def _backup_path(self, rel: str) -> Path:
        if self.backup_root is None:
            raise ValueError("Repair backup path is not configured")
        root = self.backup_root.resolve()
        path = (root / rel).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError(f"Backup path escapes the run directory: {rel}") from exc
        return path

    def restore_saved(self, *, pending: bool = True) -> None:
        if self.backup_root is None:
            return
        if not pending:
            # No validation, rollback, or unapplied pending edit is waiting on
            # this backup. It is stale from an already-recorded pass or
            # rollback; keeping it would later revert validated edits.
            self.originals.clear()
            self.succeeded = True
            self.clear_backup()
            return
        manifest = self.backup_root / "manifest.json"
        if not manifest.is_file():
            return
        try:
            paths = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise _ResumeStateError(f"Repair rollback manifest is unreadable: {exc}") from exc
        if not isinstance(paths, list) or any(
            not isinstance(rel, str) or not is_application_source(rel) for rel in paths
        ):
            raise _ResumeStateError("Repair rollback manifest contains an invalid source path")
        for rel in paths:
            try:
                _validate_edit_path(self.workspace, rel)
            except ValueError as exc:
                raise _ResumeStateError(f"Repair rollback path is no longer safe: {rel}") from exc
            saved = self._backup_path(rel)
            if not saved.is_file():
                raise _ResumeStateError(f"Repair rollback backup is missing for {rel}")
            self.originals[rel] = saved.read_bytes()
        self.succeeded = not self.originals

    def track(self, paths: list[str]) -> None:
        self.succeeded = False
        new_paths = []
        for rel in paths:
            if not is_application_source(rel):
                raise ValueError(f"Only application source files can be backed up: {rel}")
            if rel not in self.originals:
                target = _validate_edit_path(self.workspace, rel)
                self.originals[rel] = target.read_bytes()
                new_paths.append(rel)
        if new_paths:
            self._persist()

    def _persist(self) -> None:
        if self.backup_root is None:
            return
        try:
            for rel, content in self.originals.items():
                target = self._backup_path(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                temporary = target.with_name(target.name + ".tmp")
                temporary.write_bytes(content)
                temporary.replace(target)
            manifest = self.backup_root / "manifest.json"
            temporary_manifest = manifest.with_suffix(".tmp")
            temporary_manifest.write_text(
                json.dumps(sorted(self.originals), indent=2) + "\n", encoding="utf-8"
            )
            temporary_manifest.replace(manifest)
        except (OSError, ValueError) as exc:
            self.logger.log("FAILED", "Could not persist repair rollback backup", error=str(exc))
            raise

    def commit(self) -> None:
        self.succeeded = True
        self.originals.clear()
        self.clear_backup()

    def clear_backup(self) -> None:
        if self.backup_root is not None:
            shutil.rmtree(self.backup_root, ignore_errors=True)

    def rollback(self, *, remove_backup: bool = True) -> bool:
        if self.succeeded or not self.originals:
            return True
        restored = False
        try:
            for rel, content in self.originals.items():
                _validate_edit_path(self.workspace, rel).write_bytes(content)
            restored = True
            self.logger.log(
                "ROLLBACK",
                "Reverted unvalidated application edits after failed run",
                changed_files=sorted(self.originals),
            )
            self.originals.clear()
        except (OSError, ValueError) as exc:
            self.logger.log(
                "FAILED",
                "Could not revert unvalidated application edits; rollback backup was retained",
                error=str(exc),
            )
        finally:
            if restored and remove_backup:
                self.clear_backup()
        return restored


def _run_test_loop(
    args: argparse.Namespace,
    config: AgentConfig,
    workspace: Path,
    logger: EventLogger,
    client: OpenAI,
    command_env: dict[str, str],
    task_description: str,
    tokens_used: int,
    repair: _RepairTransaction,
    health: _ModelHealth | None = None,
    checkpoint: RunCheckpoint | None = None,
) -> int:
    last_failure = "Tests have not run."
    tokens_used = int(checkpoint.data.get("tokens_used", tokens_used)) if checkpoint else tokens_used
    if checkpoint and checkpoint.data.get("pending_edits"):
        pending = checkpoint.data["pending_edits"]
        edit_models = [Edit.model_validate(item) for item in pending]
        repair.track(list(dict.fromkeys(item.path for item in edit_models)))
        written: list[str] = []
        for item in edit_models:
            target = workspace / item.path
            current = target.read_text(encoding="utf-8", errors="replace")
            if current.count(item.old_text) == 1:
                written.extend(apply_edits(workspace, [item.model_dump()]))
            elif not item.new_text or item.new_text in current:
                written.append(item.path)
            else:
                raise _ResumeStateError(f"Saved pending edit no longer matches {item.path}")
        start_attempt = int(checkpoint.data.get("pending_attempt", checkpoint.data.get("repair_attempts", 0)))
        checkpoint.update(phase="repair_applied", repair_attempts=start_attempt,
                          pending_test=True, repair_validation_pending=True,
                          pending_edits=None, pending_attempt=None)
        logger.log("RESUME", "Applied saved repair response without another model request",
                   attempt=start_attempt, changed_files=list(dict.fromkeys(written)))
    test_files = runnable_test_files(workspace, limit=5000)
    slice_size = max(1, int(getattr(args, "slice_size", 8)))
    groups = [test_files[i:i + slice_size] for i in range(0, len(test_files), slice_size)] if len(test_files) > slice_size else [None]
    effective_slice_size = slice_size if len(test_files) > slice_size else None
    plan_hash = hashlib.sha256(
        json.dumps({"files": test_files, "slice_size": effective_slice_size}).encode()
    ).hexdigest()
    if checkpoint and checkpoint.data.get("test_plan_hash"):
        if checkpoint.data["test_plan_hash"] != plan_hash:
            raise _ResumeStateError(
                "Test files or slice size changed since checkpoint. Use --reset-run to rebuild the plan."
            )
    elif checkpoint:
        checkpoint.update(test_plan_hash=plan_hash, slice_index=0)
    slice_index = int(checkpoint.data.get("slice_index", 0)) if checkpoint else 0
    if not 0 <= slice_index <= len(groups):
        raise _ResumeStateError("Saved test slice index is invalid. Use --reset-run to start fresh.")
    start_attempt = int(checkpoint.data.get("repair_attempts", 0)) if checkpoint else 0
    if (checkpoint and getattr(args, "resume", False) and config.max_attempts > 0
            and start_attempt >= config.max_attempts):
        logger.log("RESUME", "Starting a new bounded repair cycle for the unfinished slice",
                   attempt=start_attempt)
        start_attempt = 0
        checkpoint.update(repair_attempts=0)
    attempt = start_attempt
    observed_tests = bool(checkpoint.data.get("observed_tests", False)) if checkpoint else False
    repair_budget = max(0.0, _stage_deadline(config, "Repair"))
    repair_remaining = repair_budget
    while slice_index < len(groups):
        if checkpoint:
            checkpoint.update(phase="tests", pending_test=True, slice_index=slice_index)
        current_group = groups[slice_index]
        if checkpoint:
            checkpoint.update(phase="tests", pending_test=True, current_slice=slice_index + 1,
                              slice_total=len(groups))
        result = run_tests(workspace, config.command_timeout_seconds, env=command_env,
                           test_files=current_group)
        if checkpoint:
            checkpoint.update(pending_test=False, last_exit_code=result["exit_code"])
        last_failure = _failure_text(result, (config.api_key,))
        logger.log(
            "TEST",
            ("Tests passed" if result["exit_code"] == 0 else "Tests failed")
            + (f" in slice {slice_index + 1}/{len(groups)}" if current_group else ""),
            attempt=attempt,
            command=result["command"],
            exit_code=result["exit_code"],
            duration_ms=result["duration_ms"],
            error=None if result["exit_code"] == 0 else last_failure[-4000:],
        )
        if result["exit_code"] == 0:
            completed_attempt = attempt
            slice_index += 1
            attempt = 0
            observed_tests = True
            if checkpoint:
                checkpoint.update(phase="tests", pending_test=False, slice_index=slice_index,
                                  repair_attempts=0, repair_validation_pending=False,
                                  observed_tests=True)
            repair.commit()
            logger.log("SUCCESS", "Task tests pass", attempt=completed_attempt)
            continue
        classification = _classify_test_failure(
            result, last_failure, plan_filtered=current_group is not None
        )
        if classification == "empty":
            no_pending_edits = not repair.originals and not (
                checkpoint and checkpoint.data.get("repair_validation_pending")
            )
            if current_group is not None and no_pending_edits and (
                observed_tests or slice_index + 1 < len(groups)
            ):
                # The slice named files that declare no tests; blame the plan,
                # not the app, and never count pending edits as validated. The
                # last slice cannot be skipped unless an earlier slice actually
                # passed, so an all-empty plan never reports success.
                logger.log(
                    "WARN",
                    f"Slice {slice_index + 1}/{len(groups)} collected no tests; advancing",
                    attempt=attempt, command=result["command"],
                    exit_code=result["exit_code"],
                )
                slice_index += 1
                attempt = 0
                if checkpoint:
                    checkpoint.update(
                        slice_index=slice_index, repair_attempts=0,
                        phase="tests", pending_test=False,
                    )
                continue
            classification = "runner"
        if classification == "runner":
            if checkpoint:
                checkpoint.update(phase="test_blocked", pending_test=True,
                                  last_exit_code=result["exit_code"])
            logger.log("FAILED", "Test command timed out or could not start; resume this test phase after resolving the command issue",
                       attempt=attempt, command=result["command"], exit_code=result["exit_code"],
                       error=last_failure[-4000:])
            return 1
        if getattr(args, "generate_tests", False) and not getattr(args, "fix_generated", False):
            logger.log("FAILED", "Generated or existing tests failed; review the trace and application behavior",
                       attempt=attempt, error=last_failure[-4000:])
            return 1
        if attempt >= config.max_attempts:
            break
        if tokens_used >= config.max_total_tokens:
            logger.log("FAILED", "Total token budget is exhausted before another repair request",
                       attempt=attempt + 1,
                       error=f"Used {tokens_used} tokens; cap is {config.max_total_tokens}.")
            return 1

        candidates = pick_relevant_files(workspace, last_failure, max_files=8, max_chars_each=8000)
        candidates = {
            path: str(redact(content, (config.api_key,)))
            for path, content in candidates.items()
        }
        if not any(is_application_source(path) for path in candidates):
            logger.log("FAILED", "No relevant application source files were available", attempt=attempt + 1)
            return 1

        if repair_remaining <= 1.0:
            logger.log(
                "FAILED",
                "Repair stage budget is exhausted; resume or use --reset-run",
                attempt=attempt + 1,
                error=(
                    f"Repair model requests used the {repair_budget:.0f}s stage "
                    f"budget across {attempt} completed attempt(s)."
                ),
            )
            return 1
        try:
            request_started = time.monotonic()
            response, usage, model_duration, served_model = _request_edit(
                client, config, task_description, last_failure, candidates,
                logger=logger, attempt=attempt + 1, project=project_summary(workspace),
                health=health, budget_seconds=repair_remaining,
            )
            repair_remaining = max(
                0.0, repair_remaining - (time.monotonic() - request_started)
            )
            input_tokens, output_tokens, cached_tokens = usage
            tokens_used += input_tokens + output_tokens
            if checkpoint:
                checkpoint.update(phase="repair_response", tokens_used=tokens_used)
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
            if tokens_used > config.max_total_tokens:
                logger.log(
                    "FAILED",
                    "Total token budget was exceeded after the model response",
                    attempt=attempt + 1,
                    error=f"Used {tokens_used} tokens; cap is {config.max_total_tokens}.",
                )
                return 1
            _validate_against_context(response, candidates)
            next_attempt = attempt + 1
            if checkpoint:
                checkpoint.update(phase="repair_response", tokens_used=tokens_used,
                                  pending_edits=[edit.model_dump() for edit in response.edits],
                                  pending_attempt=next_attempt)
            logger.log("ANALYSIS", response.analysis, attempt=attempt + 1)
            if not response.edits:
                if checkpoint:
                    checkpoint.update(phase="repair_no_edit", repair_attempts=next_attempt,
                                      pending_edits=None, pending_attempt=None)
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
            repair.track(list(dict.fromkeys(changed_paths)))
            written = apply_edits(workspace, edit_dicts)
            if checkpoint:
                checkpoint.update(phase="repair_applied", repair_attempts=next_attempt,
                                  pending_test=True, repair_validation_pending=True,
                                  pending_edits=None, pending_attempt=None)
            attempt = next_attempt
            logger.log(
                "EDIT",
                "Applied validated exact-text edits",
                attempt=attempt,
                changed_files=written,
            )
        except Exception as exc:
            if isinstance(exc, ModelUnavailableError):
                detail = str(exc)
                if "hard deadline" in detail:
                    message = (
                        "Model request hit the hard deadline for every configured model; "
                        "increase MODEL_DEADLINE_SECONDS or pin a working model with --model"
                    )
                elif "output cap" in detail or "output-token cap" in detail:
                    message = (
                        "Repair output stopped at the output-token cap for every "
                        "configured model; see the error for the cap reached and "
                        "reduce hidden reasoning"
                    )
                else:
                    message = (
                        "Model request failed for every configured model; "
                        "pin a working model with --model if free endpoints keep failing"
                    )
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

    if slice_index >= len(groups):
        if checkpoint:
            checkpoint.update(phase="complete")
        return 0
    logger.log("FAILED", "Maximum repair attempts reached for current test slice",
               attempt=attempt, error=last_failure[-4000:])
    return 1


def _run_workspace(args: argparse.Namespace, config: AgentConfig, workspace: Path,
                   logger: EventLogger, checkpoint: RunCheckpoint) -> int:
    if checkpoint.data.get("legacy_pending_edit_state"):
        raise _ResumeStateError(
            "This older checkpoint cannot prove whether pending repair edits were applied. "
            "Inspect the workspace manually, or use --reset-run."
        )
    if checkpoint.data.get("phase") == "complete":
        if checkpoint.data.get("generation_requested") and not checkpoint.data.get("generation_done"):
            raise _ResumeStateError(
                "Checkpoint marks an incomplete generation as complete. Use --reset-run to start fresh."
            )
        logger.log("RESUME", "Run was already complete; no test or model call is needed")
        return 0
    if checkpoint.data.get("bootstrap_install_pending") and not getattr(args, "bootstrap_tests", False):
        if not args.allow_install:
            logger.log("FAILED", "A dependency install is pending; resume with --allow-install")
            return 1
        command = _install_command(args)
        result = run_command(command, workspace,
                             max(config.command_timeout_seconds, _MIN_INSTALL_TIMEOUT_SECONDS),
                             env=_task_command_env(config))
        if result["exit_code"]:
            logger.log("FAILED", "Pending test setup installation failed", command=command,
                       exit_code=result["exit_code"], error=_failure_text(result, (config.api_key,))[-4000:])
            return 1
        checkpoint.update(phase="bootstrapped", bootstrap_install_pending=False)
        logger.log("BOOTSTRAP", "Completed pending dependency installation", command=command,
                   exit_code=0, duration_ms=result["duration_ms"])
    if getattr(args, "bootstrap_tests", False):
        try:
            changed = bootstrap_tests(workspace, getattr(args, "add_dependency", []), getattr(args, "remove_dependency", []))
            if changed:
                checkpoint.update(phase="bootstrap_install", bootstrap_install_pending=True)
            if changed:
                logger.log("BOOTSTRAP", "Prepared test configuration and dependency changes")
                if not args.allow_install:
                    logger.log("FAILED", "Use --allow-install to install the changed dependencies")
                    return 1
                command = _install_command(args)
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
                checkpoint.update(phase="bootstrapped", bootstrap_install_pending=False)
            elif checkpoint.data.get("bootstrap_install_pending"):
                if not args.allow_install:
                    logger.log("FAILED", "Use --allow-install to continue the pending dependency installation")
                    return 1
                command = _install_command(args)
                result = run_command(command, workspace,
                                     max(config.command_timeout_seconds, _MIN_INSTALL_TIMEOUT_SECONDS),
                                     env=_task_command_env(config))
                if result["exit_code"]:
                    logger.log("FAILED", "Test setup installation failed", command=command,
                               exit_code=result["exit_code"], error=_failure_text(result, (config.api_key,))[-4000:])
                    return 1
                checkpoint.update(phase="bootstrapped", bootstrap_install_pending=False)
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
        allow_scripts=getattr(args, "allow_install_scripts", False),
    ):
        logger.log("FAILED", "Task dependency installation failed")
        return 1

    requested_description = (
        "Fix application code to satisfy the specified behavior: "
        + str(redact(args.spec, (config.api_key,)))
        if getattr(args, "generate_tests", False)
        else (args.description or "Fix the failing frontend unit or component test.")
    )
    if getattr(args, "generate_tests", False) and not checkpoint.data.get("generation_done"):
        task_description = requested_description
        old_spec_fingerprint = checkpoint.data.get("spec_fingerprint")
        new_spec_fingerprint = hashlib.sha256((args.spec or "").encode()).hexdigest()
        if old_spec_fingerprint and old_spec_fingerprint != new_spec_fingerprint:
            checkpoint.update(pending_generated_files=None, spec_fingerprint=None)
            logger.log("RESUME", "Discarded a pending generation response for the previous specification")
        checkpoint.update(task_description=requested_description)
    else:
        task_description = checkpoint.data.get("task_description") or requested_description
    if getattr(args, "resume", False) and checkpoint.data.get("task_description") and getattr(args, "description", None) and not getattr(args, "generate_tests", False):
        if args.description != checkpoint.data["task_description"]:
            logger.log("FAILED", "Resume description differs from the saved task description; use --reset-run to start fresh")
            return 2
    if not checkpoint.data.get("task_description"):
        checkpoint.update(task_description=requested_description)
    tokens_used = int(checkpoint.data.get("tokens_used", 0))
    health = _ModelHealth(store=config.workspace_root / "runs" / ".model-health.json")
    chain = (config.model, *config.model_fallbacks)
    logger.log(
        "MODEL",
        "Model chain: "
        + ", ".join(chain)
        + f" (stage budget {config.model_deadline_seconds}s generation, "
        + f"{min(config.model_deadline_seconds, config.repair_deadline_seconds)}s repair)",
    )
    cooling = health.cooling(chain)
    if cooling:
        logger.log(
            "MODEL",
            "Recently unresponsive models will be tried last: " + ", ".join(cooling),
        )
    spec_fingerprint = hashlib.sha256((getattr(args, "spec", None) or "").encode()).hexdigest()
    if checkpoint.data.get("pending_generated_files") and not checkpoint.data.get("generation_done"):
        pending_files = checkpoint.data["pending_generated_files"]
        if checkpoint.data.get("spec_fingerprint") != spec_fingerprint:
            logger.log("FAILED", "Resume specification differs from the pending generation response; use --reset-run to start fresh")
            return 2
        missing_files = []
        for item in pending_files:
            existing = workspace / item["path"]
            if existing.is_file():
                if existing.read_text(encoding="utf-8", errors="replace") != item["content"]:
                    logger.log("FAILED", f"Pending generated file conflicts with workspace: {item['path']}; restore it or use --reset-run")
                    return 2
            else:
                missing_files.append(item)
        if missing_files:
            create_test_files(workspace, missing_files)
        tokens_used = int(checkpoint.data.get("tokens_used", tokens_used))
        checkpoint.update(phase="generated", generation_done=True, pending_generated_files=None,
                          test_plan_hash=None, slice_index=0, repair_attempts=0)
        logger.log("RESUME", "Restored generated tests from checkpoint without another model call",
                   changed_files=[item["path"] for item in pending_files])
    if checkpoint.data.get("generation_done"):
        if getattr(args, "generate_tests", False) and checkpoint.data.get("spec_fingerprint") != spec_fingerprint:
            logger.log("FAILED", "Resume specification differs from the saved generated tests; use --reset-run to start fresh")
            return 2
        logger.log("RESUME", "Skipping completed test generation")
    elif getattr(args, "generate_tests", False):
        try:
            if not (workspace / "node_modules").is_dir():
                raise ValueError("Install the task's test dependencies first or explicitly use --allow-install")
            generated_tokens = _generate(client, config, workspace, args.spec, logger,
                                         health=health, checkpoint=checkpoint)
            tokens_used = int(checkpoint.data.get("tokens_used", generated_tokens))
            checkpoint.update(phase="generated", generation_done=True,
                              spec_fingerprint=spec_fingerprint, tokens_used=tokens_used,
                              pending_generated_files=None, test_plan_hash=None, slice_index=0,
                              repair_attempts=0)
        except Exception as exc:
            logger.log("FAILED", "Test generation failed", error=str(exc))
            return 1
    repair = _RepairTransaction(workspace, logger, workspace.parent / "repair-backup")
    repair.restore_saved(
        pending=bool(
            checkpoint.data.get("repair_validation_pending")
            or checkpoint.data.get("rollback_pending")
            or checkpoint.data.get("pending_edits")
        )
    )
    if checkpoint.data.get("rollback_pending"):
        if checkpoint.data.get("repair_validation_pending") and not repair.originals:
            raise _ResumeStateError(
                "Checkpoint requires a rollback but its saved files are missing. Inspect the workspace manually."
            )
        if not repair.rollback(remove_backup=False):
            raise _ResumeStateError(
                "The previous rollback still cannot restore all files. Check file permissions and resume again."
            )
        checkpoint.update(rollback_pending=False, repair_validation_pending=False, pending_test=False)
        repair.clear_backup()
    if checkpoint.data.get("repair_validation_pending") and not repair.originals:
        raise _ResumeStateError(
            "Checkpoint contains unvalidated repair edits but their rollback backup is missing. "
            "Inspect the workspace, or use --reset-run."
        )
    interrupted = False
    try:
        return _run_test_loop(
            args, config, workspace, logger, client, command_env,
            task_description, tokens_used, repair, health=health,
            checkpoint=checkpoint,
        )
    except KeyboardInterrupt:
        interrupted = True
        if repair.originals:
            checkpoint.update(repair_validation_pending=True, pending_test=True)
        logger.log("RESUME", "Interrupted run retained its current repair and rollback backup")
        raise
    finally:
        if not repair.succeeded and not interrupted:
            try:
                checkpoint.update(
                    rollback_pending=True,
                    repair_validation_pending=bool(repair.originals),
                    pending_test=False,
                )
            except OSError as exc:
                logger.log(
                    "FAILED",
                    "Could not checkpoint rollback; source edits and backup were retained",
                    error=str(exc),
                )
            else:
                restored = repair.rollback(remove_backup=False)
                if restored:
                    try:
                        checkpoint.update(
                            rollback_pending=False,
                            repair_validation_pending=False,
                            pending_test=False,
                        )
                    except OSError as exc:
                        logger.log(
                            "FAILED",
                            "Rollback completed but checkpoint cleanup failed; backup was retained",
                            error=str(exc),
                        )
                    else:
                        repair.clear_backup()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Fix a failing frontend test in a copied task workspace.")
    parser.add_argument("--task", required=True, help="Task directory under tasks/ (for example tasks/task_001)")
    parser.add_argument("--description", help="One-line description of the intended fix")
    parser.add_argument("--generate-tests", action="store_true", help="Create new tests from the supplied specification")
    parser.add_argument("--spec", help="Intended behavior for generated tests")
    parser.add_argument("--fix-generated", action="store_true", help="Repair application code after generating tests")
    parser.add_argument("--bootstrap-tests", action="store_true", help="Set up missing Vitest infrastructure in the copy")
    parser.add_argument("--resume", action="store_true", help="Resume the saved run workspace and completed phases")
    parser.add_argument("--reset-run", action="store_true", help="Delete this task's copied workspace and start fresh")
    parser.add_argument("--add-dependency", action="append", default=[], metavar="NAME@VERSION",
                        help="Add an exactly versioned dev dependency in the copy; requires --bootstrap-tests")
    parser.add_argument("--remove-dependency", action="append", default=[], metavar="NAME",
                        help="Remove a dependency from the copy; requires --bootstrap-tests")
    parser.add_argument(
        "--allow-install",
        action="store_true",
        help="Allow dependency installation in the copied workspace when required",
    )
    parser.add_argument(
        "--allow-install-scripts",
        action="store_true",
        help="Allow npm lifecycle scripts during an explicitly allowed dependency install",
    )
    parser.add_argument("--model", metavar="MODEL", help="Override MODEL for this run only")
    parser.add_argument(
        "--fallback",
        action="append",
        default=[],
        metavar="MODEL",
        help="Replace MODEL_FALLBACKS for this run (repeatable)",
    )
    parser.add_argument(
        "--model-deadline-seconds",
        type=int,
        metavar="SECONDS",
        help="Hard wall-clock budget for the full generation stage (default: 900)",
    )
    parser.add_argument("--max-attempts", type=int, metavar="COUNT",
                        help="Set repair attempts per test slice (0 to 10, default from .env)")
    parser.add_argument("--slice-size", type=int, default=8, metavar="COUNT",
                        help="Maximum test files per slice for large suites (default: 8)")
    return parser.parse_args()


if __name__ == "__main__":
    try:
        raise SystemExit(run_agent(parse_args()))
    except KeyboardInterrupt:
        print(
            "\nInterrupted by user. Resume the saved run with --resume, or discard it with --reset-run.",
            file=sys.stderr,
        )
        raise SystemExit(130)
