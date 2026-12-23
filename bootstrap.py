"""Deterministic test setup and change reporting for copied workspaces."""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any

from logger import redact
from tools import read_path_aliases

TEST_DEPS = {
    "vitest": "3.2.4",
    "jsdom": "26.1.0",
    "@testing-library/dom": "10.4.2",
    "@testing-library/react": "16.3.0",
    "@testing-library/jest-dom": "6.9.1",
    "@testing-library/user-event": "14.6.1",
}
CONFIG_TEMPLATE = """import { defineConfig } from 'vitest/config';
import { transformWithEsbuild } from 'vite';
import path from 'node:path';

function jsxInJs() {
  return {
    name: 'jsx-in-js',
    enforce: 'pre',
    async transform(code, id) {
      if (id.includes('/node_modules/') || !/\\.m?js(?:\\?|$)/.test(id) || !code.includes('<')) {
        return null;
      }
      const result = await transformWithEsbuild(code, id, {
        loader: 'jsx',
        jsx: 'automatic',
        sourcemap: true,
      });
      return { code: result.code, map: result.map };
    },
  };
}

export default defineConfig({
  plugins: [jsxInJs()],
  esbuild: { jsx: 'automatic' },
  resolve: { alias: __ALIASES__ },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./test/setup.js'],
    exclude: ['**/node_modules/**', '**/.next/**', '**/e2e/**'],
  },
});
"""
CONFIG = CONFIG_TEMPLATE.replace(
    "__ALIASES__",
    '{"@": path.resolve(process.cwd(), "src"), "~": path.resolve(process.cwd(), "src")}',
)
SETUP = """import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

afterEach(cleanup);

if (typeof window !== 'undefined') {
  if (!window.matchMedia) {
    window.matchMedia = (query) => ({
      matches: false,
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    });
  }
  window.scrollTo = () => {};
  if (typeof window.scrollBy !== 'function') {
    window.scrollBy = () => {};
  }
  if (typeof window.requestAnimationFrame !== 'function') {
    window.requestAnimationFrame = (callback) => setTimeout(() => callback(Date.now()), 16);
    window.cancelAnimationFrame = (id) => clearTimeout(id);
  }
  if (typeof globalThis.ResizeObserver === 'undefined') {
    globalThis.ResizeObserver = class ResizeObserver {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  }
  if (typeof globalThis.IntersectionObserver === 'undefined') {
    globalThis.IntersectionObserver = class IntersectionObserver {
      constructor() {
        this.root = null;
        this.rootMargin = '';
        this.thresholds = [];
      }
      observe() {}
      unobserve() {}
      disconnect() {}
      takeRecords() {
        return [];
      }
    };
  }
  if (typeof globalThis.Element !== 'undefined' && typeof globalThis.Element.prototype.scrollIntoView !== 'function') {
    globalThis.Element.prototype.scrollIntoView = () => {};
  }
}
"""


def _has_vitest_config(root: Path) -> bool:
    if any(root.glob("vitest.config.*")):
        return True
    for name in (
        "vite.config.js", "vite.config.jsx", "vite.config.ts",
        "vite.config.mjs", "vite.config.mts",
    ):
        path = root / name
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "vitest" in text or "test:" in text:
            return True
    return False


def _config_content(root: Path) -> str:
    alias_entries = []
    for alias, target in read_path_aliases(root).items():
        target_expr = "process.cwd()" if target in {"", "."} else f"path.resolve(process.cwd(), {json.dumps(target)})"
        alias_entries.append(f"{json.dumps(alias)}: {target_expr}")
    return CONFIG_TEMPLATE.replace("__ALIASES__", "{" + ", ".join(alias_entries) + "}")


def bootstrap_tests(root: Path, additions: list[str], removals: list[str]) -> bool:
    """Prepare missing test infrastructure after validating every requested change."""
    manifest = root / "package.json"
    package = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(package, dict):
        raise ValueError("package.json must contain a JSON object")
    scripts = package.setdefault("scripts", {})
    dev = package.setdefault("devDependencies", {})
    deps = package.get("dependencies", {})
    if not all(isinstance(section, dict) for section in (scripts, dev, deps)):
        raise ValueError("Invalid package.json sections")
    changed = False
    has_vitest_dep = "vitest" in dev or "vitest" in deps
    has_jest_dep = "jest" in dev or "jest" in deps
    has_vitest_config = _has_vitest_config(root)
    has_jest_config = any(root.glob("jest.config.*"))
    has_vitest = has_vitest_dep or has_vitest_config
    has_jest = has_jest_dep or has_jest_config
    has_runner = has_vitest or has_jest
    if not has_runner and "test" in scripts:
        raise ValueError("Existing test script needs review before bootstrapping")
    # Set up Vitest for projects with no runner, or for a partial Vitest
    # dependency with no configuration. Leave existing Jest/Vitest configs alone.
    bootstrap_vitest = not has_runner or (has_vitest and not has_vitest_config and not has_jest)

    parsed_additions: list[tuple[str, str]] = []
    seen_additions: dict[str, str] = {}
    for entry in additions:
        # Exact versions only, including scoped package names.
        match = re.fullmatch(
            r"(@[a-z0-9._-]+/[a-z0-9._-]+|[a-z0-9][a-z0-9._-]*)@(\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?)",
            entry,
        )
        if not match:
            raise ValueError(f"Use a package name and exact version: {entry}")
        name, version = match.groups()
        if name in deps:
            raise ValueError(f"Dependency already exists in dependencies: {name}")
        if name in seen_additions and seen_additions[name] != version:
            raise ValueError(f"Conflicting versions requested for dependency: {name}")
        seen_additions[name] = version
        if not any(existing == (name, version) for existing in parsed_additions):
            parsed_additions.append((name, version))
    for name in removals:
        if name in TEST_DEPS:
            raise ValueError(f"Cannot remove a bootstrap test dependency: {name}")

    setup_files: list[tuple[str, str]] = []
    if bootstrap_vitest:
        for relative, content in (("vitest.config.mjs", _config_content(root)), ("test/setup.js", SETUP)):
            path = root / relative
            if path.exists():
                raise ValueError(f"Refusing to overwrite existing setup file: {relative}")
            setup_files.append((relative, content))

    # All validation is complete; now apply changes.
    if bootstrap_vitest:
        for name, version in TEST_DEPS.items():
            if name not in dev and name not in deps:
                dev[name] = version
                changed = True
    if "test" not in scripts:
        # Complete a partially configured runner without overriding existing scripts.
        scripts["test"] = "vitest run" if (bootstrap_vitest or has_vitest) else "jest --runInBand"
        changed = True
    for name, version in parsed_additions:
        if dev.get(name) != version:
            dev[name] = version
            changed = True
    for name in removals:
        for section in (dev, deps):
            if name in section:
                del section[name]
                changed = True

    created_paths: list[Path] = []
    try:
        for relative, content in setup_files:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
            created_paths.append(path)
        if changed:
            manifest.write_text(json.dumps(package, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except OSError:
        for path in created_paths:
            try:
                path.unlink()
            except OSError:
                pass
        raise
    return changed


_SKIP = {"node_modules", ".git", ".next", "dist", "coverage", "out", ".arc-test-db", "__pycache__"}


def snapshot(root: Path) -> dict[str, tuple[str, str | None]]:
    """Hash files and retain small text files for a readable report."""
    result: dict[str, tuple[str, str | None]] = {}
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if d.lower() not in _SKIP and not (Path(current) / d).is_symlink()]
        for name in files:
            path = Path(current) / name
            if name.lower().startswith(".env") or path.is_symlink() or path.suffix.lower() in {".db", ".sqlite", ".sqlite3"}:
                continue
            data = path.read_bytes()
            text = None
            if len(data) <= 200_000 and name not in {"package-lock.json", "npm-shrinkwrap.json"}:
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    pass
            result[path.relative_to(root).as_posix()] = (hashlib.sha256(data).hexdigest(), text)
    return result


def _fields(before: str | None, after: str | None) -> list[dict[str, Any]]:
    try:
        old, new = json.loads(before or "{}"), json.loads(after or "{}")
    except ValueError:
        return []
    if not isinstance(old, dict) or not isinstance(new, dict):
        return []
    changes = []
    for section in sorted(old.keys() | new.keys()):
        a, b = old.get(section), new.get(section)
        if (a is None or isinstance(a, dict)) and (b is None or isinstance(b, dict)) and (isinstance(a, dict) or isinstance(b, dict)):
            a, b = a or {}, b or {}
            for key in sorted(a.keys() | b.keys()):
                if a.get(key) != b.get(key):
                    changes.append({"field": f"{section}.{key}", "before": a.get(key), "after": b.get(key)})
        elif a != b:
            changes.append({"field": section, "before": a, "after": b})
    return changes


def write_changes(root: Path, output: Path, before: dict[str, tuple[str, str | None]],
                  secrets: tuple[str, ...]) -> None:
    def diff_lines(text: str | None) -> list[str]:
        return (text or "").replace("\r\n", "\n").splitlines(keepends=True)

    after = snapshot(root)
    entries, patches = [], []
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        if old and new and old[0] == new[0]:
            continue
        entry: dict[str, Any] = {"path": name, "change": "added" if not old else "removed" if not new else "modified"}
        a, b = old[1] if old else None, new[1] if new else None
        if Path(name).name == "package.json":
            entry["fields"] = _fields(a, b)
        entries.append(entry)
        if (not old or a is not None) and (not new or b is not None):
            patches.append("".join(difflib.unified_diff(
                diff_lines(a), diff_lines(b),
                fromfile="a/" + name if old else "/dev/null", tofile="b/" + name if new else "/dev/null")))
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.json").write_text(json.dumps(redact(entries, secrets), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output / "changes.patch").write_text(
        str(redact("\n".join(patches), secrets)), encoding="utf-8", newline=""
    )
