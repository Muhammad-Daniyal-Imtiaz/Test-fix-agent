"""Small JSONL and console logger with API-key redaction."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from colorama import Fore, Style, init


init(autoreset=True)

_SECRET_PATTERNS = (
    re.compile(r"(?i)(OPENAI_API_KEY\s*[:=]\s*)[^\s,;]+"),
    re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|secret(?:[_-]?key)?|password)\s*[:=]\s*['\"]?)[^'\"\s,;]+"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}\b"),
)
_ANSI_ESCAPE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def redact(value: Any, secrets: tuple[str, ...] = ()) -> Any:
    if isinstance(value, str):
        cleaned = value
        for secret in secrets:
            if secret:
                cleaned = cleaned.replace(secret, "[REDACTED]")
        for pattern in _SECRET_PATTERNS:
            if pattern.groups:
                cleaned = pattern.sub(r"\1[REDACTED]", cleaned)
            else:
                cleaned = pattern.sub("[REDACTED]", cleaned)
        return cleaned
    if isinstance(value, list):
        return [redact(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: redact(item, secrets) for key, item in value.items()}
    return value


def _safe_console(text: str) -> str:
    """Keep console printing from crashing on Unicode-unsafe terminals."""
    encoding = getattr(sys.stdout, "encoding", None)
    if not encoding:
        return text
    try:
        return text.encode(encoding, errors="replace").decode(encoding, errors="replace")
    except (LookupError, ValueError):
        return text


class EventLogger:
    FIELDS = (
        "ts",
        "stage",
        "message",
        "attempt",
        "command",
        "exit_code",
        "duration_ms",
        "input_tokens",
        "output_tokens",
        "cached_tokens",
        "error",
        "changed_files",
    )

    def __init__(self, trace_path: Path, secrets: tuple[str, ...] = ()) -> None:
        self.trace_path = trace_path
        self.secrets = secrets
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)

    def log(
        self,
        stage: str,
        message: str,
        *,
        attempt: int | None = None,
        command: str | None = None,
        exit_code: int | None = None,
        duration_ms: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_tokens: int | None = None,
        error: str | None = None,
        changed_files: list[str] | None = None,
    ) -> None:
        event = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "stage": stage,
            "message": message,
            "attempt": attempt,
            "command": command,
            "exit_code": exit_code,
            "duration_ms": duration_ms,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cached_tokens": cached_tokens,
            "error": error,
            "changed_files": changed_files,
        }
        safe_event = redact(event, self.secrets)
        with self.trace_path.open("a", encoding="utf-8") as trace:
            trace.write(json.dumps(safe_event, ensure_ascii=False) + "\n")

        color = Fore.GREEN if stage == "SUCCESS" else Fore.RED if stage == "FAILED" else Fore.CYAN
        print(_safe_console(f"{color}[{stage}]{Style.RESET_ALL} {safe_event['message']}"))
        if stage == "FAILED" and safe_event.get("error"):
            detail = " ".join(_ANSI_ESCAPE.sub("", str(safe_event["error"])).split())
            if detail:
                print(_safe_console(f"  {detail[:400]}"))
