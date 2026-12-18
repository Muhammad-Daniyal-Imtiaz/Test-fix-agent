"""Bounded command execution and safe workspace file operations."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
from pathlib import Path
from typing import Any


IGNORED_DIRS = {"node_modules", ".git", "dist", ".next", "coverage", "out"}
FORBIDDEN_PARTS = {"node_modules", ".git", ".next"}
FORBIDDEN_NAMES = {
    ".env",
    ".env.local",
    ".env.development",
    ".env.production",
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "bun.lock",
    "bun.lockb",
}
SOURCE_SUFFIXES = {".js", ".jsx", ".ts", ".tsx"}


def is_test_path(path: str) -> bool:
    parts = Path(path).parts
    name = Path(path).name.lower()
    return any(part.lower() in {"__tests__", "test", "tests", "__mocks__"} for part in parts[:-1]) or any(
        marker in name for marker in (".test.", ".spec.", "_test.", "_spec.")
    )


def create_test_files(root: Path, files: list[dict[str, str]]) -> list[str]:
    """Create new test files only, after validating the entire batch."""
    if not 1 <= len(files) <= 3:
        raise ValueError("Generate between one and three test files")
    prepared: dict[Path, str] = {}
    for item in files:
        rel = item["path"]
        path = _validate_edit_path(root, rel)
        if not is_test_path(rel) or path.suffix.lower() not in SOURCE_SUFFIXES:
            raise ValueError(f"Generated path must be a JS/TS test file: {rel}")
        if path.exists() or path in prepared:
            raise ValueError(f"Generated test already exists or is duplicated: {rel}")
        content = item["content"]
        if not content.strip() or len(content) > 30000:
            raise ValueError(f"Invalid generated test size: {rel}")
        import re
        if re.search(r"\b(?:it|test|describe)\s*\.\s*(?:skip|only|todo|failing)\b|\b(?:xit|xtest|xdescribe|fit|fdescribe)\s*\(", content):
            raise ValueError(f"Skipped or focused tests are refused: {rel}")
        if not re.search(r"\bexpect\s*\(", content):
            raise ValueError(f"Generated test needs an assertion: {rel}")
        if re.search(r"\bexpect\s*\(\s*(?:true|false|1|0|null|undefined)\s*\)\s*\.\s*(?:toBe|toEqual|toStrictEqual|toBeTruthy|toBeFalsy)\s*\(", content):
            raise ValueError(f"Unconditional assertions are refused: {rel}")
        prepared[path] = content
    for path, content in prepared.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8", newline="") as output:
            output.write(content)
    return [path.relative_to(root.resolve()).as_posix() for path in prepared]


def run_command(
    cmd: str,
    cwd: Path,
    timeout: int,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run a command without a shell and return bounded execution details."""
    started = time.monotonic()
    try:
        argv = shlex.split(cmd)
        if os.name == "nt" and argv and argv[0] in {"npm", "npx"}:
            # npm and npx are batch shims on Windows. These commands come from
            # fixed internal strings, so invoke cmd.exe without shell=True.
            command_line = subprocess.list2cmdline(argv)
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_line]
        completed = subprocess.run(
            argv,
            cwd=cwd,
            shell=False,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=env,
            check=False,
        )
        return {
            "exit_code": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout or ""
        stderr = exc.stderr or ""
        if isinstance(stdout, bytes):
            stdout = stdout.decode("utf-8", errors="replace")
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        note = f"Command timed out after {timeout} seconds."
        return {
            "exit_code": 124,
            "stdout": stdout,
            "stderr": (stderr + "\n" + note).strip(),
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    except OSError as exc:
        return {
            "exit_code": 127,
            "stdout": "",
            "stderr": f"Could not start command: {exc}",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }


def detect_test_command(workspace: Path) -> tuple[str, Path]:
    """Choose a test command from the project's scripts and dependencies."""
    package_path = workspace / "package.json"
    package: dict[str, Any] = {}
    if package_path.is_file():
        try:
            package = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            package = {}

    scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
    if isinstance(scripts, dict) and "test" in scripts:
        return "npm test", workspace

    all_dependencies: dict[str, Any] = {}
    if isinstance(package, dict):
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            values = package.get(section, {})
            if isinstance(values, dict):
                all_dependencies.update(values)

    has_vitest_config = any(
        (workspace / name).is_file()
        for name in ("vitest.config.js", "vitest.config.jsx", "vitest.config.ts", "vitest.config.mjs")
    )
    if not has_vitest_config:
        for name in ("vite.config.js", "vite.config.jsx", "vite.config.ts", "vite.config.mjs"):
            config_path = workspace / name
            if config_path.is_file():
                try:
                    config_text = config_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "vitest" in config_text or "test:" in config_text:
                    has_vitest_config = True
                    break
    if has_vitest_config or "vitest" in all_dependencies:
        return "npx vitest run", workspace

    has_jest_config = any(
        (workspace / name).is_file()
        for name in ("jest.config.js", "jest.config.cjs", "jest.config.mjs", "jest.config.ts")
    )
    if has_jest_config or "jest" in all_dependencies:
        return "npx jest --runInBand", workspace

    return "npm test", workspace


def run_tests(
    workspace: Path,
    timeout: int = 180,
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    command, cwd = detect_test_command(workspace)
    result = run_command(command, cwd, timeout, env=env)
    return {"command": command, "cwd": cwd, **result}


def _safe_path(root: Path, rel_path: str | Path) -> Path:
    root_resolved = root.resolve()
    candidate = (root_resolved / Path(rel_path)).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError as exc:
        raise ValueError(f"Path is outside the workspace: {rel_path}") from exc
    return candidate


def _validate_edit_path(root: Path, rel_path: str | Path) -> Path:
    relative = Path(rel_path)
    if relative.is_absolute() or not relative.parts:
        raise ValueError(f"Edit path must be relative: {rel_path}")
    if any(part.lower() in FORBIDDEN_PARTS for part in relative.parts):
        raise ValueError(f"Edits to protected paths are refused: {rel_path}")
    if relative.name.lower() in FORBIDDEN_NAMES or relative.name.lower().startswith(".env"):
        raise ValueError(f"Edits to protected files are refused: {rel_path}")
    return _safe_path(root, relative)


def read_file(root: Path, rel_path: str, max_chars: int = 8000) -> str:
    path = _safe_path(root, rel_path)
    if not path.is_file():
        raise FileNotFoundError(f"Not a file inside the workspace: {rel_path}")
    if path.name.lower().startswith(".env"):
        raise ValueError("Environment files are never read into model prompts")
    content = path.read_text(encoding="utf-8", errors="replace")
    return content[:max_chars]


def list_files(root: Path, limit: int = 200, ignore: set[str] | None = None) -> list[str]:
    ignored = IGNORED_DIRS | (ignore or set())
    root_resolved = root.resolve()
    found: list[str] = []
    for current, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(name for name in dirnames if name not in ignored)
        for filename in sorted(filenames):
            path = Path(current) / filename
            if filename.lower().startswith(".env"):
                continue
            try:
                path.resolve().relative_to(root_resolved)
            except ValueError:
                continue
            found.append(path.relative_to(root_resolved).as_posix())
            if len(found) >= limit:
                return found
    return found


def apply_edits(root: Path, edits: list[dict[str, str]]) -> list[str]:
    """Validate all exact replacements, then write changed files under root."""
    prepared: dict[Path, str] = {}
    for edit in edits:
        if set(edit) != {"path", "old_text", "new_text"}:
            raise ValueError("Each edit must contain only path, old_text, and new_text")
        rel_path = edit["path"]
        old_text = edit["old_text"]
        new_text = edit["new_text"]
        if not isinstance(rel_path, str) or not isinstance(old_text, str) or not isinstance(new_text, str):
            raise ValueError("Edit path and text fields must be strings")
        path = _validate_edit_path(root, rel_path)
        current = prepared.get(path)
        if current is None:
            if not path.is_file():
                raise FileNotFoundError(f"Edit target does not exist: {rel_path}")
            current = path.read_text(encoding="utf-8", errors="replace")
        occurrences = current.count(old_text)
        if occurrences != 1:
            raise ValueError(
                f"old_text for {rel_path} must occur exactly once; found {occurrences} times"
            )
        prepared[path] = current.replace(old_text, new_text, 1)

    changed: list[str] = []
    for path, content in prepared.items():
        path.write_text(content, encoding="utf-8", newline="")
        changed.append(path.relative_to(root.resolve()).as_posix())
    return changed


def pick_relevant_files(
    root: Path,
    error_output: str,
    max_files: int = 6,
    max_chars_each: int = 8000,
) -> dict[str, str]:
    """Pick stack-referenced files, then source files and tests."""
    available = list_files(root)
    available_set = set(available)
    selected: list[str] = []

    import re

    for match in re.finditer(
        r"(?:[A-Za-z]:[/\\])?[^\s():]+\.(?:js|jsx|ts|tsx)", error_output
    ):
        raw = match.group(0).replace("\\", "/")
        marker = "/src/"
        if marker in raw:
            raw = "src/" + raw.split(marker, 1)[1]
        raw = raw.lstrip("./")
        if raw in available_set and raw not in selected:
            selected.append(raw)
        if len(selected) >= max_files:
            break

    source_files = [
        path
        for path in available
        if Path(path).suffix.lower() in SOURCE_SUFFIXES
        and ("test" not in Path(path).name.lower())
        and ("spec" not in Path(path).name.lower())
    ]
    test_files = [
        path
        for path in available
        if Path(path).suffix.lower() in SOURCE_SUFFIXES
        and ("test" in Path(path).name.lower() or "spec" in Path(path).name.lower())
    ]
    for path in source_files + test_files:
        if path not in selected:
            selected.append(path)
        if len(selected) >= max_files:
            break

    candidates: dict[str, str] = {}
    for path in selected[:max_files]:
        try:
            candidates[path] = read_file(root, path, max_chars_each)
        except (OSError, ValueError):
            continue
    return candidates
