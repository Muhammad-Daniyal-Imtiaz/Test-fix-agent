"""Configuration loading for the test-fix agent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import dotenv_values, load_dotenv


PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_MAX_OUTPUT_TOKENS = 32_000
MAX_OUTPUT_TOKENS_LIMIT = 32_000


@dataclass(frozen=True)
class AgentConfig:
    max_attempts: int
    command_timeout_seconds: int
    model_timeout_seconds: int
    max_total_tokens: int
    workspace_root: Path
    model: str
    base_url: str
    api_key: str
    api_mode: str
    debug: bool
    dotenv_keys: tuple[str, ...]
    model_fallbacks: tuple[str, ...] = ()
    model_deadline_seconds: int = 900
    repair_deadline_seconds: int = 300
    max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS


def _int_setting(name: str, default: int, minimum: int = 1) -> int:
    """Read an integer override from the environment with a clear error."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer number of seconds, got {raw!r}") from exc
    if value < minimum:
        raise ValueError(f"{name} must be at least {minimum}, got {value}")
    return value


def load_config() -> AgentConfig:
    """Load settings from the project .env without replacing existing env vars."""
    dotenv_path = PROJECT_ROOT / ".env"
    dotenv_keys = tuple(key for key in dotenv_values(dotenv_path) if key)
    load_dotenv(dotenv_path, override=False)

    missing = [
        key
        for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "MODEL")
        if not os.getenv(key, "").strip()
    ]
    if missing:
        raise ValueError(
            "Missing required environment variables: " + ", ".join(missing)
        )

    api_mode = os.getenv("ARC_OPENAI_API_MODE", "chat_completions").strip()
    if api_mode != "chat_completions":
        raise ValueError("ARC_OPENAI_API_MODE must be chat_completions in v1")

    primary_model = os.environ["MODEL"].strip()
    max_output_tokens = _int_setting("MODEL_MAX_OUTPUT_TOKENS", DEFAULT_MAX_OUTPUT_TOKENS)
    if max_output_tokens > MAX_OUTPUT_TOKENS_LIMIT:
        raise ValueError(
            f"MODEL_MAX_OUTPUT_TOKENS must be {MAX_OUTPUT_TOKENS_LIMIT} or less"
        )
    fallbacks = tuple(
        name.strip()
        for name in os.getenv("MODEL_FALLBACKS", "").split(",")
        if name.strip() and name.strip() != primary_model
    )

    return AgentConfig(
        max_attempts=_int_setting("MAX_ATTEMPTS", 3, minimum=0),
        command_timeout_seconds=_int_setting("COMMAND_TIMEOUT_SECONDS", 180),
        model_timeout_seconds=_int_setting("MODEL_TIMEOUT_SECONDS", 300),
        model_deadline_seconds=_int_setting("MODEL_DEADLINE_SECONDS", 900),
        repair_deadline_seconds=_int_setting("REPAIR_DEADLINE_SECONDS", 300),
        max_output_tokens=max_output_tokens,
        max_total_tokens=_int_setting("MAX_TOTAL_TOKENS", 120_000),
        workspace_root=PROJECT_ROOT,
        model=primary_model,
        base_url=os.environ["OPENAI_BASE_URL"].strip(),
        api_key=os.environ["OPENAI_API_KEY"].strip(),
        api_mode=api_mode,
        debug=os.getenv("ARC_DEBUG", "").strip().lower() in {"1", "true", "yes"},
        dotenv_keys=dotenv_keys,
        model_fallbacks=tuple(dict.fromkeys(fallbacks)),
    )
