"""Atomic run checkpoints for resuming copied-workspace phases."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any


def directory_fingerprint(root: Path) -> str:
    digest = hashlib.sha256()
    skip = {".git", "node_modules", ".next", "dist", "coverage", "out", "__pycache__"}
    for path in sorted(root.rglob("*")):
        if any(part.lower() in skip for part in path.relative_to(root).parts):
            continue
        if path.is_symlink() or not path.is_file() or path.name.lower().startswith(".env"):
            continue
        rel = path.relative_to(root).as_posix().encode()
        digest.update(len(rel).to_bytes(4, "big")); digest.update(rel)
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


class RunCheckpoint:
    def __init__(self, path: Path, data: dict[str, Any]) -> None:
        self.path = path
        self.data = data

    @classmethod
    def create(cls, path: Path, source: Path) -> "RunCheckpoint":
        obj = cls(path, {
            "version": 1,
            "source_fingerprint": directory_fingerprint(source),
            "phase": "copied",
            "bootstrap_install_pending": False,
            "generation_done": False,
            "spec_fingerprint": None,
            "tokens_used": 0,
            "repair_attempts": 0,
            "pending_test": False,
        })
        obj.save()
        return obj

    @classmethod
    def load(cls, path: Path, source: Path) -> "RunCheckpoint":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Checkpoint must contain a JSON object")
        if data.get("version") != 1:
            raise ValueError("Unsupported checkpoint version")
        if data.get("source_fingerprint") != directory_fingerprint(source):
            raise ValueError("Source task changed since the saved run. Start a fresh run.")
        return cls(path, data)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)

    def update(self, **values: Any) -> None:
        self.data.update(values)
        self.save()
