"""Checkpoint resume, rollback crash-safety, and test-plan invariants."""

from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import unittest
from pathlib import Path

import tools
from checkpoint import RunCheckpoint
from tests.test_support import (
    FakeClient,
    args_for,
    make_completion,
    make_task,
    run_agent_with,
    seed_backup,
)


APP_SOURCE = "export default function App(){return <p>Hello</p>}\n"
PACKAGE_JSON = json.dumps({"name": "x", "scripts": {"test": "vitest run"}}) + "\n"
TEST_SOURCE = "import App from './App.jsx';\ntest('x', () => { expect(App).toBeTruthy(); });\n"


def base_files() -> dict[str, str]:
    return {
        "src/App.jsx": APP_SOURCE,
        "src/App.test.jsx": TEST_SOURCE,
        "package.json": PACKAGE_JSON,
    }


def plan_hash(workspace: Path, slice_size: int = 8) -> str:
    test_files = tools.runnable_test_files(workspace, limit=5000)
    effective = slice_size if len(test_files) > slice_size else None
    return hashlib.sha256(
        json.dumps({"files": test_files, "slice_size": effective}).encode()
    ).hexdigest()


def prepare_run(
    root: Path,
    files: dict[str, str] | None = None,
    *,
    checkpoint_values: dict | None = None,
    workspace_writes: dict[str, str] | None = None,
    backup: dict[str, bytes] | None = None,
):
    task = make_task(root, files or base_files())
    run_dir = root / "runs" / "sample"
    workspace = run_dir / "workspace"
    shutil.copytree(task, workspace)
    checkpoint = RunCheckpoint.create(run_dir / "checkpoint.json", task)
    if checkpoint_values:
        checkpoint.update(**checkpoint_values)
    for rel, content in (workspace_writes or {}).items():
        target = workspace / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    if backup:
        seed_backup(run_dir / "repair-backup", backup)
    return task, run_dir, workspace, checkpoint


def read_trace(run_dir: Path) -> str:
    return (run_dir / "trace.jsonl").read_text(encoding="utf-8")


class RollbackResumeTests(unittest.TestCase):
    def test_stale_backup_from_already_passed_slice_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            validated = "export default function App(){return <p>Validated</p>}\n"
            task, run_dir, workspace, checkpoint = prepare_run(
                root,
                checkpoint_values={
                    "phase": "tests",
                    "slice_index": 1,
                    "repair_attempts": 0,
                    "repair_validation_pending": False,
                    "rollback_pending": False,
                },
                workspace_writes={"src/App.jsx": validated},
                backup={"src/App.jsx": APP_SOURCE.encode()},
            )
            checkpoint.update(test_plan_hash=plan_hash(workspace))
            client = FakeClient([])
            code = run_agent_with(root, args_for(resume=True), client, {})
            self.assertEqual(code, 0)
            self.assertEqual(
                (workspace / "src" / "App.jsx").read_text(encoding="utf-8"),
                validated,
            )
            self.assertFalse((run_dir / "repair-backup").exists())
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "complete")
            self.assertNotIn("ROLLBACK", read_trace(run_dir))
            self.assertFalse(ckpt["repair_validation_pending"])
            self.assertFalse(ckpt["rollback_pending"])

    def test_pending_rollback_resumes_restoring_original_file(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            edited = "export default function App(){return <p>Unvalidated</p>}\n"
            task, run_dir, workspace, checkpoint = prepare_run(
                root,
                checkpoint_values={
                    "phase": "tests",
                    "slice_index": 0,
                    "repair_attempts": 1,
                    "repair_validation_pending": True,
                    "rollback_pending": True,
                },
                workspace_writes={"src/App.jsx": edited},
                backup={"src/App.jsx": APP_SOURCE.encode()},
            )
            checkpoint.update(test_plan_hash=plan_hash(workspace))
            client = FakeClient([])
            code = run_agent_with(root, args_for(resume=True), client, {})
            self.assertEqual(code, 0)
            self.assertEqual(
                (workspace / "src" / "App.jsx").read_text(encoding="utf-8"),
                APP_SOURCE,
            )
            self.assertFalse((run_dir / "repair-backup").exists())
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "complete")
            self.assertFalse(ckpt["rollback_pending"])
            self.assertFalse(ckpt["repair_validation_pending"])
            self.assertIn("ROLLBACK", read_trace(run_dir))

    def test_unvalidated_edits_without_backup_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task, run_dir, workspace, checkpoint = prepare_run(
                root,
                checkpoint_values={
                    "phase": "tests",
                    "slice_index": 0,
                    "repair_attempts": 1,
                    "repair_validation_pending": True,
                    "rollback_pending": False,
                },
                workspace_writes={
                    "src/App.jsx": "export default function App(){return <p>Unvalidated</p>}\n"
                },
            )
            checkpoint.update(test_plan_hash=plan_hash(workspace))
            code = run_agent_with(root, args_for(resume=True), FakeClient([]), {})
            self.assertEqual(code, 2)
            self.assertIn(
                "Checkpoint contains unvalidated repair edits",
                read_trace(run_dir),
            )

    def test_pending_edit_mismatch_is_a_resume_state_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task, run_dir, workspace, checkpoint = prepare_run(
                root,
                checkpoint_values={
                    "phase": "repair_response",
                    "pending_edits": [
                        {
                            "path": "src/App.jsx",
                            "old_text": "MISSING_TEXT",
                            "new_text": "<b>NEW</b>",
                        }
                    ],
                    "pending_attempt": 1,
                    "pending_test": True,
                },
            )
            code = run_agent_with(root, args_for(resume=True), FakeClient([]), {})
            self.assertEqual(code, 2)
            trace = read_trace(run_dir)
            self.assertIn("Saved run state does not match", trace)
            self.assertIn("Saved pending edit no longer matches src/App.jsx", trace)

    def test_pending_deleted_text_replay_succeeds_without_model_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task, run_dir, workspace, checkpoint = prepare_run(
                root,
                checkpoint_values={
                    "phase": "repair_response",
                    "pending_edits": [
                        {
                            "path": "src/App.jsx",
                            "old_text": "<span />",
                            "new_text": "",
                        }
                    ],
                    "pending_attempt": 1,
                    "pending_test": True,
                },
            )
            client = FakeClient([])
            code = run_agent_with(root, args_for(resume=True), client, {})
            self.assertEqual(code, 0)
            self.assertEqual(client.chat.completions.calls, [])
            self.assertIn("Applied saved repair response", read_trace(run_dir))
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "complete")
            self.assertFalse((run_dir / "repair-backup").exists())

    def test_exhausted_repair_resume_runs_a_fresh_bounded_cycle(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_task(root, base_files())
            edit_json = json.dumps(
                {
                    "analysis": "fix",
                    "edits": [
                        {
                            "path": "src/App.jsx",
                            "old_text": "<p>Hello</p>",
                            "new_text": "<p>Hello</p><span />",
                        }
                    ],
                    "confidence": 0.9,
                }
            )
            fail = {
                "exit_code": 1,
                "stdout": "AssertionError: still failing\n",
                "stderr": "",
                "duration_ms": 5,
            }
            client = FakeClient([make_completion(edit_json)])
            code = run_agent_with(
                root,
                args_for(max_attempts=1),
                client,
                {"test_result": fail},
            )
            self.assertEqual(code, 1)
            run_dir = root / "runs" / "sample"
            workspace = run_dir / "workspace"
            self.assertEqual(
                (workspace / "src" / "App.jsx").read_text(encoding="utf-8"),
                APP_SOURCE,
            )
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["repair_attempts"], 1)
            calls = {"tests": 0}

            def test_result(cmd, extra):
                calls["tests"] += 1
                if calls["tests"] == 1:
                    return fail
                return {
                    "exit_code": 0,
                    "stdout": "passed\n",
                    "stderr": "",
                    "duration_ms": 5,
                }

            client2 = FakeClient([make_completion(edit_json)])
            code = run_agent_with(
                root,
                args_for(resume=True, max_attempts=1),
                client2,
                {"test_result": test_result},
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(client2.chat.completions.calls), 1)
            self.assertIn(
                "<span />",
                (workspace / "src" / "App.jsx").read_text(encoding="utf-8"),
            )
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "complete")

    def test_changed_slice_plan_is_rejected_on_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {
                "src/App.jsx": APP_SOURCE,
                "package.json": PACKAGE_JSON,
            }
            for index in range(9):
                files[f"src/t{index}.test.jsx"] = TEST_SOURCE
            make_task(root, files)

            def test_result(cmd, extra):
                if extra and len(extra) == 8:
                    return {
                        "exit_code": 0,
                        "stdout": "passed\n",
                        "stderr": "",
                        "duration_ms": 5,
                    }
                return {
                    "exit_code": 124,
                    "stdout": "",
                    "stderr": "Command timed out after 30 seconds.",
                    "duration_ms": 5,
                }

            client = FakeClient([])
            code = run_agent_with(
                root, args_for(slice_size=8), client, {"test_result": test_result}
            )
            self.assertEqual(code, 1)
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "test_blocked")
            self.assertEqual(ckpt["slice_index"], 1)
            client2 = FakeClient([])
            code = run_agent_with(
                root,
                args_for(resume=True, slice_size=4),
                client2,
                {"test_result": test_result},
            )
            self.assertEqual(code, 2)
            self.assertIn("slice size changed", read_trace(run_dir))

    def test_pending_install_resumes_without_bootstrap_flag(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task, run_dir, workspace, checkpoint = prepare_run(
                root,
                checkpoint_values={
                    "phase": "bootstrap_install",
                    "bootstrap_install_pending": True,
                },
            )
            state: dict = {}
            client = FakeClient([])
            code = run_agent_with(
                root,
                args_for(resume=True, bootstrap_tests=False, allow_install=True),
                client,
                state,
            )
            self.assertEqual(code, 0)
            self.assertIn(
                ("npm install --ignore-scripts", None), state["commands"]
            )
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertFalse(ckpt["bootstrap_install_pending"])
            self.assertEqual(ckpt["phase"], "complete")


if __name__ == "__main__":
    unittest.main()
