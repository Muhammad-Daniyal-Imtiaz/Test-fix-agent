"""Shared test doubles for offline agent checks."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from config import AgentConfig, DEFAULT_MAX_OUTPUT_TOKENS


def make_config(tmp_path: Path, **overrides: Any) -> AgentConfig:
    values: dict[str, Any] = {
        "max_attempts": 3,
        "command_timeout_seconds": 180,
        "model_timeout_seconds": 300,
        "max_total_tokens": 120_000,
        "workspace_root": tmp_path,
        "model": "fake-primary",
        "base_url": "https://example.invalid/v1",
        "api_key": "test-secret-value",
        "api_mode": "chat_completions",
        "debug": False,
        "dotenv_keys": (),
        "model_fallbacks": (),
        "model_deadline_seconds": 900,
        "repair_deadline_seconds": 300,
        "max_output_tokens": DEFAULT_MAX_OUTPUT_TOKENS,
    }
    values.update(overrides)
    return AgentConfig(**values)


class RecordingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, str, dict[str, Any]]] = []

    def log(self, stage: str, message: str, **kwargs: Any) -> None:
        self.events.append((stage, message, kwargs))

    def messages(self, stage: str | None = None) -> list[str]:
        return [
            message
            for event_stage, message, _ in self.events
            if stage is None or event_stage == stage
        ]


class FakeCompletions:
    def __init__(self, outcomes: list[Any]) -> None:
        self.outcomes = list(outcomes)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.outcomes:
            raise AssertionError("Fake client received more requests than expected")
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeClient:
    def __init__(self, outcomes: list[Any]) -> None:
        self.chat = SimpleNamespace(completions=FakeCompletions(outcomes))


def make_completion(
    content: str,
    *,
    finish_reason: str = "stop",
    input_tokens: int = 5,
    output_tokens: int = 10,
    model: str = "fake-primary",
) -> Any:
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content),
                finish_reason=finish_reason,
            )
        ],
        usage=SimpleNamespace(
            prompt_tokens=input_tokens,
            completion_tokens=output_tokens,
            prompt_tokens_details=SimpleNamespace(cached_tokens=0),
        ),
        model=model,
    )


class RecordingHealth:
    def __init__(self) -> None:
        self.successes: list[str] = []
        self.failures: list[tuple[str, bool]] = []

    def order(self, models: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(models)

    def record_success(self, model: str) -> None:
        self.successes.append(model)

    def record_failure(self, model: str, *, deadline: bool = False) -> None:
        self.failures.append((model, deadline))


def seed_backup(backup_root: Path, originals: dict[str, bytes]) -> None:
    for rel, content in originals.items():
        target = backup_root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    backup_root.mkdir(parents=True, exist_ok=True)
    (backup_root / "manifest.json").write_text(
        json.dumps(sorted(originals)) + "\n", encoding="utf-8"
    )


def make_task(root: Path, files: dict[str, str], name: str = "sample") -> Path:
    task = root / "tasks" / name
    for rel, content in files.items():
        path = task / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return task


def args_for(**overrides: Any) -> Any:
    from types import SimpleNamespace

    values: dict[str, Any] = {
        "task": "tasks/sample",
        "description": None,
        "generate_tests": False,
        "spec": None,
        "fix_generated": False,
        "bootstrap_tests": False,
        "add_dependency": [],
        "remove_dependency": [],
        "allow_install": True,
        "allow_install_scripts": False,
        "resume": False,
        "reset_run": False,
        "slice_size": 8,
        "max_attempts": None,
        "model": None,
        "fallback": [],
        "model_deadline_seconds": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def runner_factory(state: dict[str, Any]):
    """Build a fake run_command that simulates installs and scripted tests."""

    def runner(cmd, cwd, timeout, env=None, extra_args=None):
        state.setdefault("commands", []).append(
            (cmd, list(extra_args) if extra_args else None)
        )
        if cmd.startswith("npm install"):
            (Path(cwd) / "node_modules").mkdir(exist_ok=True)
            return {"exit_code": 0, "stdout": "", "stderr": "", "duration_ms": 5}
        result = state.get("test_result")
        if callable(result):
            result = result(cmd, extra_args)
        if result is None:
            result = {"exit_code": 0, "stdout": "tests passed\n", "stderr": "", "duration_ms": 5}
        return result

    return runner


def run_agent_with(
    root: Path,
    args: Any,
    client: FakeClient,
    state: dict[str, Any],
    *,
    config_overrides: dict[str, Any] | None = None,
):
    """Run the agent against a fake client and command runner."""

    from unittest.mock import patch

    import agent
    import tools

    cfg = make_config(root, **(config_overrides or {}))
    runner = runner_factory(state)
    with patch.object(agent, "load_config", return_value=cfg), \
         patch.object(agent, "OpenAI", lambda **kwargs: client), \
         patch.object(agent, "run_command", side_effect=runner), \
         patch.object(tools, "run_command", side_effect=runner):
        return agent.run_agent(args)
