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

TEST_DEPS = {
    "vitest": "3.2.4",
    "jsdom": "26.1.0",
    "@testing-library/dom": "10.4.2",
    "@testing-library/react": "16.3.0",
    "@testing-library/jest-dom": "6.9.1",
    "@testing-library/user-event": "14.6.1",
}
CONFIG = """import { defineConfig } from 'vitest/config';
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
  resolve: { alias: { '@': path.resolve(process.cwd(), 'src') } },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: ['./test/setup.js'],
    exclude: ['**/node_modules/**', '**/.next/**', '**/e2e/**'],
  },
});
"""
SETUP = """import '@testing-library/jest-dom/vitest';
import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

afterEach(cleanup);
"""


def bootstrap_tests(root: Path, additions: list[str], removals: list[str]) -> bool:
    """Update the copied npm manifest. Return whether npm install is needed."""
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
    has_runner = any(name in dev or name in deps for name in ("vitest", "jest"))
    has_runner = has_runner or any(root.glob("vitest.config.*")) or any(root.glob("jest.config.*"))
    if not has_runner and "test" in scripts:
        raise ValueError("Existing test script needs review before bootstrapping")
    if not has_runner:
        for name, version in TEST_DEPS.items():
            if name not in dev and name not in deps:
                dev[name] = version
                changed = True
        scripts["test"] = "vitest run"
        changed = True
        for relative, content in (("vitest.config.mjs", CONFIG), ("test/setup.js", SETUP)):
            path = root / relative
            if path.exists():
                raise ValueError(f"Refusing to overwrite existing setup file: {relative}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    for entry in additions:
        # Exact versions only, including scoped package names.
        match = re.fullmatch(r"(@[a-z0-9._-]+/[a-z0-9._-]+|[a-z0-9][a-z0-9._-]*)@(\d+\.\d+\.\d+(?:-[a-zA-Z0-9.-]+)?)", entry)
        if not match:
            raise ValueError(f"Use a package name and exact version: {entry}")
        name, version = match.groups()
        if name in deps:
            raise ValueError(f"Dependency already exists in dependencies: {name}")
        if dev.get(name) != version:
            dev[name] = version
            changed = True
    for name in removals:
        if name in TEST_DEPS:
            raise ValueError(f"Cannot remove a bootstrap test dependency: {name}")
        for section in (dev, deps):
            if name in section:
                del section[name]
                changed = True
    if changed:
        manifest.write_text(json.dumps(package, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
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
                (a or "").splitlines(keepends=True), (b or "").splitlines(keepends=True),
                fromfile="a/" + name if old else "/dev/null", tofile="b/" + name if new else "/dev/null")))
    output.mkdir(parents=True, exist_ok=True)
    (output / "summary.json").write_text(json.dumps(redact(entries, secrets), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    (output / "changes.patch").write_text(str(redact("\n".join(patches), secrets)), encoding="utf-8")
