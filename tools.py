"""Bounded command execution and safe workspace file operations."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import signal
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

_IMPORT_RE = re.compile(
    r"""(?:\bfrom\s+|\bimport\s*\(\s*|\brequire\s*\(\s*|\bimport\s+)['"]([^'"]+)['"]"""
)
_STOP_WORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "then",
    "should", "will", "must", "can", "all", "each", "its", "are", "was", "were",
    "has", "have", "not", "but", "you", "your", "they", "them", "their", "when",
    "what", "which", "while", "there", "here", "about", "does", "doing", "use",
    "using", "used", "via", "per", "than", "also", "only", "after", "before",
}
_KEYWORD_SYNONYMS = {
    "navigation": ("nav", "menu", "header", "link"),
    "navigate": ("nav", "menu", "router", "link"),
    "click": ("click", "onclick", "press", "fireevent", "userevent"),
    "clicking": ("click", "onclick", "press", "fireevent", "userevent"),
    "display": ("render", "show", "text", "visible"),
    "displays": ("render", "show", "text", "visible"),
    "increment": ("count", "increment", "plus", "add"),
    "decrement": ("count", "decrement", "minus", "sub"),
    "form": ("form", "input", "submit", "field"),
    "submit": ("submit", "onsubmit", "save"),
    "error": ("error", "invalid", "failed", "message"),
    "loading": ("loading", "pending", "spinner"),
}
_ENTRY_NAMES = {"app", "index", "main", "layout", "page"}


def is_test_path(path: str) -> bool:
    parts = Path(path).parts
    name = Path(path).name.lower()
    return any(part.lower() in {"__tests__", "test", "tests", "__mocks__"} for part in parts[:-1]) or any(
        marker in name for marker in (".test.", ".spec.", "_test.", "_spec.")
    )


def is_test_file(path: str) -> bool:
    """Return whether a source path is a candidate test file by name or location."""
    parsed = Path(path)
    if parsed.suffix.lower() not in SOURCE_SUFFIXES:
        return False
    name = parsed.name.lower()
    if any(part.lower() == "__tests__" for part in parsed.parts[:-1]):
        return True
    return any(marker in name for marker in (".test.", ".spec.", "_test.", "_spec."))


_TEST_DECL_RE = re.compile(
    r"(?m)^\s*(?:describe|it|test|bench)(?:\s*\.\s*\w+)*\s*\("
)
_EXCLUDED_TEST_DIRS = {"e2e", "test-e2e", "playwright", "cypress"}


def declares_tests(root: Path, rel: str) -> bool:
    """Return whether a file under a test directory actually declares a test.

    A path alone is not enough: __tests__/setup.js and helpers are importable
    modules, and passing them to a runner filter can collect zero tests.
    """
    try:
        content = (root / rel).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return bool(_TEST_DECL_RE.search(content))


def runnable_test_files(root: Path, limit: int = 5000) -> list[str]:
    """List files a runner would collect real tests from, in stable order."""
    selected: list[str] = []
    for path in list_files(root, limit=limit):
        if not is_test_file(path):
            continue
        parts = {part.lower() for part in Path(path).parts}
        if parts & _EXCLUDED_TEST_DIRS:
            continue
        name = Path(path).name.lower()
        named = any(marker in name for marker in (".test.", ".spec.", "_test.", "_spec."))
        if not named and not declares_tests(root, path):
            continue
        selected.append(path)
    return selected


_NON_APP_NAME_RE = re.compile(
    r"(?:^|[.-])(?:test|tests|testing|mock|mocks|setup)(?:[.-]|$)", re.IGNORECASE
)
_GENERATED_TEST_NAME_RE = re.compile(r"\.(?:test|spec)\.(?:js|jsx|ts|tsx)$", re.IGNORECASE)
_JSX_IN_JS_RE = re.compile(r"(?:=>\s*|\breturn\s*|[=(]\s*)<\s*(?:[A-Za-z][\w.-]*\b|>)")


def is_generated_test_path(path: str) -> bool:
    """Return whether a new test file name is discovered by Vitest and Jest defaults."""
    parsed = Path(path)
    if parsed.suffix.lower() not in SOURCE_SUFFIXES:
        return False
    if any(part.lower() == "__mocks__" for part in parsed.parts[:-1]):
        return False
    return bool(_GENERATED_TEST_NAME_RE.search(parsed.name))


def is_application_source(path: str) -> bool:
    """Return whether a file is an application source file the model may edit."""
    parsed = Path(path)
    name = parsed.name.lower()
    return (
        parsed.suffix.lower() in SOURCE_SUFFIXES
        and not is_test_path(path)
        and ".config." not in name
        and not _NON_APP_NAME_RE.search(name)
        and not any(
            part.lower() in {"scripts", "config", "__mocks__", "mocks", "fixtures", "__fixtures__"}
            for part in parsed.parts[:-1]
        )
    )


def _strip_json_comments(text: str) -> str:
    """Strip JSONC comments and trailing commas without touching strings."""
    result: list[str] = []
    index = 0
    in_string = False
    escaped = False
    while index < len(text):
        char = text[index]
        if in_string:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
            result.append(char)
            index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "/":
            while index < len(text) and text[index] not in "\r\n":
                index += 1
            continue
        if char == "/" and index + 1 < len(text) and text[index + 1] == "*":
            index += 2
            while index + 1 < len(text) and not (text[index] == "*" and text[index + 1] == "/"):
                index += 1
            index += 2
            continue
        result.append(char)
        index += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(result))


def read_path_aliases(root: Path) -> dict[str, str]:
    """Read wildcard path aliases from jsconfig.json or tsconfig.json."""
    aliases = {"@": "src", "~": "src"}
    for name in ("jsconfig.json", "tsconfig.json"):
        path = root / name
        if not path.is_file():
            continue
        try:
            data = json.loads(_strip_json_comments(path.read_text(encoding="utf-8", errors="replace")))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        options = data.get("compilerOptions")
        if not isinstance(options, dict) or not isinstance(options.get("paths"), dict):
            continue
        base = options.get("baseUrl", ".")
        base = base.replace("\\", "/") if isinstance(base, str) and base.strip() else "."
        parsed: dict[str, str] = {}
        for pattern, targets in options["paths"].items():
            if not isinstance(pattern, str) or "*" in pattern.rstrip("/*").strip("*"):
                continue
            wildcard = pattern.endswith("/*")
            if not wildcard and "*" in pattern:
                continue
            if not isinstance(targets, list) or not targets or not isinstance(targets[0], str):
                continue
            target = targets[0].replace("\\", "/")
            if wildcard:
                if not target.endswith("/*"):
                    continue
                key = pattern[:-2].rstrip("/")
                target_base = target[:-2]
            else:
                if "*" in target:
                    continue
                key = pattern.rstrip("/")
                target_base = target
            if not key:
                continue
            relative_target = posixpath.normpath(posixpath.join(base, target_base))
            if relative_target == ".." or relative_target.startswith("../"):
                continue
            parsed[key] = relative_target
        if parsed:
            aliases = parsed
            aliases.setdefault("~", "src")
            break
    return aliases


def _import_specs(content: str) -> list[str]:
    return _IMPORT_RE.findall(content)


def resolve_local_import(
    root: Path,
    importer: str,
    spec: str,
    available: set[str] | None = None,
    aliases: dict[str, str] | None = None,
) -> str | None:
    """Resolve a local import to an existing workspace source file."""
    raw = spec.strip().split("?", 1)[0].split("#", 1)[0].replace("\\", "/")
    if not raw:
        return None
    available = available if available is not None else set(list_files(root, limit=5000))
    importer_dir = posixpath.dirname(importer.replace("\\", "/"))
    candidates: list[str] = []
    if raw.startswith("."):
        joined = posixpath.normpath(posixpath.join(importer_dir, raw))
        if joined == ".." or joined.startswith("../"):
            return None
        candidates.append(joined)
    elif raw.startswith("/"):
        joined = posixpath.normpath(raw.lstrip("/"))
        if joined == ".." or joined.startswith("../"):
            return None
        candidates.append(joined)
    else:
        for alias, target in sorted(
            (aliases or read_path_aliases(root)).items(), key=lambda item: len(item[0]), reverse=True
        ):
            if raw == alias or raw.startswith(alias + "/"):
                rest = raw[len(alias):].lstrip("/")
                joined = posixpath.normpath(posixpath.join(target, rest)) if target not in {"", "."} else posixpath.normpath(rest or ".")
                if joined == ".." or joined.startswith("../"):
                    return None
                candidates.append(joined)
                break
        else:
            return None

    for candidate in candidates:
        if candidate in {"", "."}:
            continue
        variants = [candidate]
        suffix = posixpath.splitext(candidate)[1].lower()
        if suffix in SOURCE_SUFFIXES:
            stem = candidate[: -len(suffix)]
            for extension in (".ts", ".tsx", ".js", ".jsx"):
                if extension != suffix:
                    variants.append(stem + extension)
        for base in variants:
            if base in available and Path(base).suffix.lower() in SOURCE_SUFFIXES:
                return base
            for extension in (".js", ".jsx", ".ts", ".tsx"):
                trial = base + extension
                if trial in available:
                    return trial
            for extension in (".js", ".jsx", ".ts", ".tsx"):
                trial = posixpath.join(base, "index" + extension) if base else "index" + extension
                if trial in available:
                    return trial
    return None


def local_imports(
    root: Path,
    importer: str,
    content: str,
    available: set[str] | None = None,
    aliases: dict[str, str] | None = None,
) -> list[str]:
    available = available if available is not None else set(list_files(root, limit=5000))
    aliases = aliases if aliases is not None else read_path_aliases(root)
    resolved: list[str] = []
    for spec in _import_specs(content):
        target = resolve_local_import(root, importer, spec, available, aliases)
        if target and target not in resolved and target != importer:
            resolved.append(target)
    return resolved


_IMPORT_STATEMENT_RE = re.compile(
    r"^[ \t]*import\s+(?!\()(?P<clause>[^;]*?)\s+from\s+['\"](?P<spec>[^'\"]+)['\"]",
    re.DOTALL | re.MULTILINE,
)
_REQUIRE_DEFAULT_RE = re.compile(
    r"\b(?:const|let|var)\s+(?P<name>[A-Za-z_$][\w$]*)\s*=\s*require\(\s*['\"](?P<spec>[^'\"]+)['\"]\s*\)"
)
_REQUIRE_DESTRUCTURE_RE = re.compile(
    r"\b(?:const|let|var)\s*\{(?P<clause>[^}]*)\}\s*=\s*require\(\s*['\"](?P<spec>[^'\"]+)['\"]\s*\)",
    re.DOTALL,
)
_DYNAMIC_IMPORT_RE = re.compile(r"\bimport\s*\(\s*['\"]([^'\"]+)['\"]\s*\)")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][\w$]*$")


def _static_import_bindings(clause: str) -> list[str]:
    """Extract local identifiers introduced by an import clause."""
    cleaned = re.sub(r"^\s*type\s+", "", clause.strip())
    bindings: list[str] = []
    default_part = cleaned
    if "{" in cleaned:
        default_part, named_part = cleaned.split("{", 1)
        named_part = named_part.split("}", 1)[0]
        for item in named_part.split(","):
            entry = re.sub(r"^\s*type\s+", "", item.strip())
            if not entry:
                continue
            entry = re.split(r"\s+as\s+", entry)[-1].strip()
            if _IDENTIFIER_RE.fullmatch(entry):
                bindings.append(entry)
    namespace = re.search(r"\*\s+as\s+([A-Za-z_$][\w$]*)", default_part)
    if namespace:
        bindings.append(namespace.group(1))
    default_name = default_part.split("*", 1)[0].strip().rstrip(",").strip()
    if default_name and _IDENTIFIER_RE.fullmatch(default_name):
        bindings.append(default_name)
    return bindings


def _uses_application_import(
    root: Path,
    importer: str,
    content: str,
    available: set[str],
    aliases: dict[str, str],
) -> bool:
    """Return whether an imported application binding is used by the test body."""
    app_bindings: list[str] = []
    for match in _IMPORT_STATEMENT_RE.finditer(content):
        target = resolve_local_import(root, importer, match.group("spec"), available, aliases)
        if not target or not is_application_source(target):
            continue
        app_bindings.extend(_static_import_bindings(match.group("clause")))
    for match in _REQUIRE_DEFAULT_RE.finditer(content):
        target = resolve_local_import(root, importer, match.group("spec"), available, aliases)
        if target and is_application_source(target):
            app_bindings.append(match.group("name"))
    for match in _REQUIRE_DESTRUCTURE_RE.finditer(content):
        target = resolve_local_import(root, importer, match.group("spec"), available, aliases)
        if not target or not is_application_source(target):
            continue
        for item in match.group("clause").split(","):
            entry = item.strip()
            if not entry:
                continue
            entry = re.split(r"\s*:\s*", entry)[-1].strip().split("=", 1)[0].strip()
            if _IDENTIFIER_RE.fullmatch(entry):
                app_bindings.append(entry)
    for match in _DYNAMIC_IMPORT_RE.finditer(content):
        target = resolve_local_import(root, importer, match.group(1), available, aliases)
        if target and is_application_source(target):
            return True
    if not app_bindings:
        return False
    body = _IMPORT_STATEMENT_RE.sub("", content)
    body = _REQUIRE_DEFAULT_RE.sub("", body)
    body = _REQUIRE_DESTRUCTURE_RE.sub("", body)
    return any(
        re.search(rf"(?<![\w$]){re.escape(binding)}(?![\w$])", body)
        for binding in app_bindings
    )


_MISSING_HELPER_PATTERNS = (
    ("screen", r"(?<![\w$.])screen\s*[.\[]"),
    ("render", r"(?<![\w$.])render\s*\("),
    ("fireEvent", r"(?<![\w$.])fireEvent\s*\."),
    ("waitFor", r"(?<![\w$.])waitFor\s*\("),
    ("within", r"(?<![\w$.])within\s*\("),
    ("act", r"(?<![\w$.])act\s*\("),
    ("cleanup", r"(?<![\w$.])cleanup\s*\("),
    ("userEvent", r"(?<![\w$.])userEvent\s*\."),
)


def _missing_testing_library_imports(content: str) -> list[str]:
    imported: set[str] = set()
    for match in _IMPORT_STATEMENT_RE.finditer(content):
        imported.update(_static_import_bindings(match.group("clause")))
    for match in _REQUIRE_DEFAULT_RE.finditer(content):
        imported.add(match.group("name"))
    for match in _REQUIRE_DESTRUCTURE_RE.finditer(content):
        for item in match.group("clause").split(","):
            entry = re.sub(r"^\s*type\s+", "", item.strip())
            if not entry:
                continue
            entry = re.split(r"\s*:\s*", entry)[-1].strip().split("=", 1)[0].strip()
            if _IDENTIFIER_RE.fullmatch(entry):
                imported.add(entry)
    body = _IMPORT_STATEMENT_RE.sub("", content)
    body = _REQUIRE_DEFAULT_RE.sub("", body)
    body = _REQUIRE_DESTRUCTURE_RE.sub("", body)
    missing: list[str] = []
    for name, pattern in _MISSING_HELPER_PATTERNS:
        if name in imported:
            continue
        escaped = re.escape(name)
        if re.search(rf"\b(?:const|let|var|function|class)\s+{escaped}\b", body):
            continue
        if re.search(
            rf"\b(?:const|let|var)\s*\{{[^}}]*\b{escaped}(?:\s*(?:,|=)[^}}]*|\s*)\}}\s*(?::[^=]+)?=",
            body,
        ):
            continue
        if re.search(pattern, body):
            missing.append(name)
    return missing


def _validate_test_file_content(rel: str, content: str) -> None:
    if not content.strip() or len(content) > 30000:
        raise ValueError(f"Invalid generated test size: {rel}")
    if Path(rel).suffix.lower() == ".js" and _JSX_IN_JS_RE.search(content):
        raise ValueError(f"Generated .js test contains JSX; use a .jsx or .tsx filename: {rel}")
    if re.search(
        r"\b(?:it|test|describe)\s*\.\s*(?:skip|only|todo|failing)\b"
        r"|\b(?:xit|xtest|xdescribe|fit|fdescribe)\s*\(",
        content,
    ):
        raise ValueError(f"Skipped or focused tests are refused: {rel}")
    if not re.search(r"\bexpect\s*\(", content):
        raise ValueError(f"Generated test needs an assertion: {rel}")
    if re.search(
        r"\bexpect\s*\(\s*(?:true|false|1|0|null|undefined)\s*\)\s*\."
        r"\s*(?:toBe|toEqual|toStrictEqual|toBeTruthy|toBeFalsy)\s*\(",
        content,
    ):
        raise ValueError(f"Unconditional assertions are refused: {rel}")
    if re.search(r"\.toHaveAttribute\s*\(\s*['\"]on[a-z][a-z0-9_-]*['\"]", content, re.IGNORECASE):
        raise ValueError(
            f"React event handlers are props, not DOM attributes; assert behavior instead: {rel}"
        )
    missing = _missing_testing_library_imports(content)
    if missing:
        raise ValueError(
            f"Generated test uses Testing Library helper(s) without importing them: "
            f"{', '.join(missing)} ({rel})"
        )


def validate_test_files(root: Path, files: list[dict[str, str]]) -> dict[Path, str]:
    """Validate an entire generated test batch without writing any files."""
    if not 1 <= len(files) <= 3:
        raise ValueError("Generate between one and three test files")
    available = set(list_files(root, limit=5000))
    aliases = read_path_aliases(root)
    prepared: dict[Path, str] = {}
    for item in files:
        rel = item.get("path")
        content = item.get("content")
        if not isinstance(rel, str) or not isinstance(content, str):
            raise ValueError("Generated test path and content must be strings")
        path = _validate_edit_path(root, rel)
        if not is_generated_test_path(rel):
            raise ValueError(
                f"Generated path must be a JS/TS test file ending in .test.<ext> or .spec.<ext>: {rel}"
            )
        if path.exists() or path in prepared:
            raise ValueError(f"Generated test already exists or is duplicated: {rel}")
        normalized = path.relative_to(root.resolve()).as_posix()
        _validate_test_file_content(normalized, content)
        imports = local_imports(root, normalized, content, available, aliases)
        if not any(is_application_source(imported) for imported in imports):
            raise ValueError(
                f"Generated test must import an existing application source file: {rel}"
            )
        if not _uses_application_import(root, normalized, content, available, aliases):
            raise ValueError(
                f"Generated test must use an imported binding from an application source file: {rel}"
            )
        prepared[path] = content
    return prepared


def create_test_files(root: Path, files: list[dict[str, str]]) -> list[str]:
    """Create new test files only, after validating the entire batch."""
    prepared = validate_test_files(root, files)
    created: list[Path] = []
    try:
        for path, content in prepared.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("x", encoding="utf-8", newline="") as output:
                created.append(path)
                output.write(content)
    except OSError:
        for path in created:
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return [path.relative_to(root.resolve()).as_posix() for path in prepared]


def _as_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _terminate_process_tree(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(process.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
            return
        except (OSError, subprocess.SubprocessError):
            pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
            return
        except (OSError, ProcessLookupError):
            pass
    try:
        process.kill()
    except OSError:
        pass


def _split_command(cmd: str) -> list[str]:
    if os.name != "nt":
        return shlex.split(cmd)
    parts = shlex.split(cmd, posix=False)
    cleaned: list[str] = []
    for part in parts:
        if len(part) >= 2 and part[0] == part[-1] and part[0] in {"'", '"'}:
            part = part[1:-1]
        cleaned.append(part)
    return cleaned


def run_command(
    cmd: str,
    cwd: Path,
    timeout: int,
    env: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    """Run a command without a shell and always clean up child processes on timeout."""
    started = time.monotonic()
    try:
        argv = _split_command(cmd)
        if extra_args:
            if argv and argv[0].lower() == "npm":
                argv.extend(["--", *extra_args])
            else:
                argv.extend(extra_args)
        if os.name == "nt" and argv and argv[0] in {"npm", "npx"}:
            # npm and npx are batch shims on Windows. These commands come from
            # fixed internal strings, so invoke cmd.exe without shell=True.
            command_line = subprocess.list2cmdline(argv)
            argv = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", command_line]
        popen_kwargs: dict[str, Any] = {
            "cwd": cwd,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
            "env": env,
        }
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(argv, **popen_kwargs)
    except (OSError, ValueError) as exc:
        return {
            "exit_code": 127,
            "stdout": "",
            "stderr": f"Could not start command: {exc}",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }

    try:
        stdout, stderr = process.communicate(timeout=timeout)
        return {
            "exit_code": process.returncode,
            "stdout": stdout or "",
            "stderr": stderr or "",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
    except subprocess.TimeoutExpired as exc:
        partial_stdout = _as_text(exc.stdout)
        partial_stderr = _as_text(exc.stderr)
        _terminate_process_tree(process)
        try:
            stdout_tail, stderr_tail = process.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except OSError:
                pass
            stdout_tail, stderr_tail = "", ""
        note = f"Command timed out after {timeout} seconds."
        stdout = partial_stdout + _as_text(stdout_tail)
        stderr = (partial_stderr + _as_text(stderr_tail) + "\n" + note).strip()
        return {
            "exit_code": 124,
            "stdout": stdout,
            "stderr": stderr,
            "duration_ms": int((time.monotonic() - started) * 1000),
        }


def detect_test_command(workspace: Path) -> tuple[str, Path]:
    """Choose a reliable non-interactive test command from the project."""
    package_path = workspace / "package.json"
    package: dict[str, Any] = {}
    if package_path.is_file():
        try:
            package = json.loads(package_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            package = {}

    all_dependencies: dict[str, Any] = {}
    if isinstance(package, dict):
        for section in ("dependencies", "devDependencies", "optionalDependencies"):
            values = package.get(section, {})
            if isinstance(values, dict):
                all_dependencies.update(values)

    has_vitest_config = any(
        (workspace / name).is_file()
        for name in (
            "vitest.config.js", "vitest.config.jsx", "vitest.config.ts",
            "vitest.config.mjs", "vitest.config.mts", "vitest.config.cjs",
        )
    )
    if not has_vitest_config:
        for name in (
            "vite.config.js", "vite.config.jsx", "vite.config.ts",
            "vite.config.mjs", "vite.config.mts",
        ):
            config_path = workspace / name
            if config_path.is_file():
                try:
                    config_text = config_path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                if "vitest" in config_text or "test:" in config_text:
                    has_vitest_config = True
                    break
    has_vitest = has_vitest_config or "vitest" in all_dependencies

    has_jest_config = any(
        (workspace / name).is_file()
        for name in (
            "jest.config.js", "jest.config.cjs", "jest.config.mjs",
            "jest.config.ts", "jest.config.json",
        )
    )
    has_jest = has_jest_config or "jest" in all_dependencies

    scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
    test_script = scripts.get("test") if isinstance(scripts, dict) else None
    if isinstance(test_script, str):
        lowered = " ".join(test_script.lower().split())
        watch_flag = bool(re.search(r"--watch(?:all)?(?=\s|$)", lowered))
        vitest_watch = (
            "vitest" in lowered
            and not watch_flag
            and not re.search(r"\bvitest\s+(?:run|related)\b", lowered)
            and not re.search(r"\bvitest\s+watch\b", lowered)
            and "--run" not in lowered
        )
        if watch_flag or vitest_watch or re.search(r"\bvitest\s+watch\b", lowered):
            if has_vitest or "vitest" in lowered:
                return "npx vitest run", workspace
            if has_jest or "jest" in lowered:
                return "npx jest --ci --runInBand", workspace
        return "npm test", workspace

    if has_vitest:
        return "npx vitest run", workspace
    if has_jest:
        return "npx jest --runInBand", workspace
    return "npm test", workspace


def run_tests(
    workspace: Path,
    timeout: int = 180,
    env: dict[str, str] | None = None,
    test_files: list[str] | None = None,
) -> dict[str, Any]:
    command, cwd = detect_test_command(workspace)
    if test_files is None:
        result = run_command(command, cwd, timeout, env=env)
    else:
        result = run_command(command, cwd, timeout, env=env, extra_args=test_files)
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
    """Validate exact replacements and enforce the application-source policy."""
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
        if not is_application_source(rel_path):
            raise ValueError(f"Only application source files may be edited: {rel_path}")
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
        raw = path.read_bytes().decode("utf-8", errors="replace")
        crlf_count = raw.count("\r\n")
        lf_count = raw.count("\n") - crlf_count
        newline = "\r\n" if crlf_count > lf_count else "\n"
        normalized = content.replace("\r\n", "\n").replace("\r", "\n")
        if newline != "\n":
            normalized = normalized.replace("\n", newline)
        path.write_bytes(normalized.encode("utf-8"))
        changed.append(path.relative_to(root.resolve()).as_posix())
    return changed


def _keyword_variants(word: str) -> set[str]:
    variants = {word}
    if word.endswith("s") and len(word) > 3:
        variants.add(word[:-1])
    if word.endswith("es") and len(word) > 4:
        variants.add(word[:-2])
    if word.endswith("ing") and len(word) > 5:
        variants.add(word[:-3])
    variants.update(_KEYWORD_SYNONYMS.get(word, ()))
    return {variant for variant in variants if len(variant) >= 3}


def _keywords(text: str) -> list[str]:
    variants: list[str] = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if len(word) < 3 or word in _STOP_WORDS:
            continue
        for variant in _keyword_variants(word):
            if variant not in variants:
                variants.append(variant)
        if len(variants) >= 48:
            break
    return variants


def select_generation_files(root: Path, spec: str, max_files: int = 12) -> list[str]:
    """Rank application files by path/content overlap with the specification."""
    available = list_files(root, limit=5000)
    sources = [path for path in available if is_application_source(path)]
    if not sources:
        return []
    keywords = _keywords(spec)
    scored: list[tuple[int, int, str]] = []
    for path in sources:
        path_lower = path.lower()
        try:
            content_lower = read_file(root, path, max_chars=20000).lower()
        except (OSError, ValueError):
            content_lower = ""
        score = 0
        for keyword in keywords:
            if keyword in path_lower:
                score += 6
            if keyword in content_lower:
                score += 2
        stem = Path(path).stem.lower()
        if stem in _ENTRY_NAMES:
            score += 1
        scored.append((-score, len(path), path))
    scored.sort()
    return [path for _, _, path in scored[:max_files]]


def _detect_runner(root: Path, package: dict[str, Any], command: str) -> str:
    """Return the detected test runner even when the command is `npm test`."""
    lowered_command = command.lower()
    for runner in ("vitest", "jest"):
        if runner in lowered_command:
            return runner
    scripts = package.get("scripts")
    test_script = scripts.get("test") if isinstance(scripts, dict) else None
    if isinstance(test_script, str):
        lowered_script = test_script.lower()
        for runner in ("vitest", "jest"):
            if runner in lowered_script:
                return runner
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        values = package.get(section)
        if isinstance(values, dict):
            for runner in ("vitest", "jest"):
                if runner in values:
                    return runner
    if any(root.glob("vitest.config.*")):
        return "vitest"
    if any(root.glob("jest.config.*")):
        return "jest"
    return "unknown"


def project_summary(root: Path) -> dict[str, Any]:
    """Return non-secret project metadata useful for test generation."""
    package_path = root / "package.json"
    if not package_path.is_file():
        return {}
    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(package, dict):
        return {}
    summary: dict[str, Any] = {}
    if isinstance(package.get("name"), str):
        summary["name"] = package["name"]
    for section in ("dependencies", "devDependencies"):
        values = package.get(section)
        if isinstance(values, dict):
            summary[section] = {
                str(name): str(version)
                for name, version in sorted(values.items())
                if isinstance(name, str) and isinstance(version, str)
            }
    test_command, _ = detect_test_command(root)
    summary["test_command"] = test_command
    summary["test_runner"] = _detect_runner(root, package, test_command)
    summary["path_aliases"] = read_path_aliases(root)
    return summary


def _error_file_candidates(root: Path, available: list[str], error_output: str) -> list[str]:
    found: list[str] = []
    ordered = sorted(available, key=len, reverse=True)
    pattern = re.compile(
        r"(?:file:///)?(?:[A-Za-z]:)?[^\s'\"`(){}\[\]:]+\.(?:js|jsx|ts|tsx)(?![A-Za-z0-9])"
    )
    for match in pattern.finditer(error_output):
        raw = match.group(0).replace("\\", "/")
        if raw.startswith("file:///"):
            raw = raw[len("file:///"):]
        raw = re.sub(r"^(?:\./)+", "", raw)
        lookup = raw.lower()
        for candidate in ordered:
            candidate_lower = candidate.lower()
            if lookup == candidate_lower or lookup.endswith("/" + candidate_lower):
                if candidate not in found:
                    found.append(candidate)
                break
    return found


def pick_relevant_files(
    root: Path,
    error_output: str,
    max_files: int = 8,
    max_chars_each: int = 8000,
) -> dict[str, str]:
    """Pick error-referenced files and the import graph of failing tests."""
    available = list_files(root, limit=5000)
    available_set = set(available)
    error_paths = _error_file_candidates(root, available, error_output)
    referenced_app = [path for path in error_paths if is_application_source(path)]
    referenced_tests = [
        path for path in error_paths
        if not is_application_source(path) and (is_test_file(path) or is_test_path(path))
    ]

    aliases = read_path_aliases(root)
    failing_tests = list(referenced_tests)
    if not failing_tests:
        failing_tests = [path for path in available if is_test_file(path)][:3]
    dependency_sources: list[str] = []
    queue = list(dict.fromkeys(failing_tests))
    visited = set(queue)
    while queue and len(visited) < 120:
        current = queue.pop(0)
        try:
            content = read_file(root, current, max_chars=40000)
        except (OSError, ValueError):
            continue
        for target in local_imports(root, current, content, available_set, aliases):
            if target in visited:
                continue
            visited.add(target)
            if is_application_source(target):
                dependency_sources.append(target)
                queue.append(target)
            elif is_test_path(target) or is_test_file(target):
                queue.append(target)

    source_files = [path for path in available if is_application_source(path)]
    test_files = [path for path in available if is_test_file(path) and not is_application_source(path)]
    selected: list[str] = []
    for bucket in (referenced_app, referenced_tests, dependency_sources, source_files, test_files):
        for path in bucket:
            if path in available_set and path not in selected:
                selected.append(path)
            if len(selected) >= max_files:
                break
        if len(selected) >= max_files:
            break

    candidates: dict[str, str] = {}
    for path in selected[:max_files]:
        try:
            candidates[path] = read_file(root, path, max_chars_each)
        except (OSError, ValueError):
            continue
    return candidates
