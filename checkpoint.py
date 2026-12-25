"""Atomic run checkpoints for resuming copied-workspace phases."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any


CHECKPOINT_VERSION = 2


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
            "version": CHECKPOINT_VERSION,
            "run_id": uuid.uuid4().hex,
            "started_at": time.time(),
            "source_fingerprint": directory_fingerprint(source),
            "phase": "copied",
            "active_seconds": 0.0,
            "observed_tests": False,
            "bootstrap_install_pending": False,
            "generation_done": False,
            "spec_fingerprint": None,
            "tokens_used": 0,
            "repair_attempts": 0,
            "pending_test": False,
            "generation_requested": False,
            "repair_validation_pending": False,
            "rollback_pending": False,
        })
        obj.save()
        return obj

    @classmethod
    def load(cls, path: Path, source: Path) -> "RunCheckpoint":
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Checkpoint must contain a JSON object")
        version = data.get("version")
        if version not in {1, CHECKPOINT_VERSION}:
            raise ValueError("Unsupported checkpoint version")
        if data.get("source_fingerprint") != directory_fingerprint(source):
            raise ValueError("Source task changed since the saved run. Start a fresh run.")
        if version == 1:
            data["version"] = CHECKPOINT_VERSION
            data.setdefault("run_id", uuid.uuid4().hex)
            data.setdefault("started_at", time.time())
            data.setdefault("active_seconds", 0.0)
            data.setdefault("observed_tests", False)
            data.setdefault("generation_requested", bool(data.get("generation_done")))
            data.setdefault(
                "repair_validation_pending",
                bool(data.get("repair_attempts", 0))
                and data.get("phase") in {"repair_applied", "tests", "test_blocked"},
            )
            data.setdefault("rollback_pending", False)
            if data.get("phase") == "repair_response" and data.get("pending_edits"):
                data["legacy_pending_edit_state"] = True
            migrated = cls(path, data)
            migrated.save()
            return migrated
        return cls(path, data)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self.path)

    def update(self, **values: Any) -> None:
        self.data.update(values)
        self.save()
