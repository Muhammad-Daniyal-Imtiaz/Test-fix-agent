"""Failure classification, test planning, repair budgeting, and timing tests."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import tools
from checkpoint import RunCheckpoint
from tests.test_support import (
    FakeClient,
    RecordingLogger,
    args_for,
    make_completion,
    make_config,
    make_task,
    run_agent_with,
)


APP_SOURCE = "export default function App(){return <p>Hello</p>}\n"
PACKAGE_JSON = json.dumps({"name": "x", "scripts": {"test": "vitest run"}}) + "\n"
TEST_SOURCE = "import App from './App.jsx';\ntest('x', () => { expect(App).toBeTruthy(); });\n"


def seed_test_project(root: Path, count: int = 1) -> None:
    files = {"src/App.jsx": APP_SOURCE, "package.json": PACKAGE_JSON}
    for index in range(count):
        files[f"src/t{index}.test.jsx"] = TEST_SOURCE
    make_task(root, files)


class FailureClassificationTests(unittest.TestCase):
    def test_hard_runner_failures_are_never_app_failures(self) -> None:
        cases = [
            ({"exit_code": 124}, ""),
            ({"exit_code": 126}, ""),
            ({"exit_code": 127}, ""),
            ({"exit_code": 1}, 'npm error Missing script: "test"'),
            ({"exit_code": 1}, "npm error could not determine executable to run"),
            ({"exit_code": 1}, "Startup Error: failed to load setup"),
            ({"exit_code": 1}, "Failed to load vitest config"),
            ({"exit_code": 1}, "Cannot find module 'vitest'"),
            ({"exit_code": 1}, "Cannot find package '@vitest/runner'"),
        ]
        for result, output in cases:
            for filtered in (False, True):
                with self.subTest(output=output, filtered=filtered):
                    self.assertEqual(
                        agent._classify_test_failure(
                            result, output, plan_filtered=filtered
                        ),
                        "runner",
                    )

    def test_application_failures_remain_repairable(self) -> None:
        cases = [
            "Cannot find module './Header'",
            "Cannot find package 'left-pad'",
            "AssertionError: expected 1 but received 0",
            "TestingLibraryElementError: Unable to find an element",
        ]
        for output in cases:
            for filtered in (False, True):
                with self.subTest(output=output, filtered=filtered):
                    self.assertEqual(
                        agent._classify_test_failure(
                            {"exit_code": 1}, output, plan_filtered=filtered
                        ),
                        "app",
                    )

    def test_empty_suite_output_is_only_skippable_for_filtered_slices(self) -> None:
        outputs = [
            "No tests found, exiting with code 1",
            "No test files found, exiting with code 1",
            "Test Files  no tests\n      Tests  0 tests ran",
        ]
        for output in outputs:
            with self.subTest(output=output):
                self.assertEqual(
                    agent._classify_test_failure(
                        {"exit_code": 1}, output, plan_filtered=False
                    ),
                    "runner",
                )
                self.assertEqual(
                    agent._classify_test_failure(
                        {"exit_code": 1}, output, plan_filtered=True
                    ),
                    "empty",
                )


class RunnableTestFileTests(unittest.TestCase):
    def test_helpers_and_setup_are_excluded_from_the_test_plan(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            files = {
                "src/App.jsx": APP_SOURCE,
                "src/App.test.jsx": TEST_SOURCE,
                "src/__tests__/Header.jsx": "test('header', () => expect(true).toBe(true));\n",
                "src/__tests__/named.test.jsx": "export const placeholder = 1;\n",
                "src/__tests__/uses-each.js": "describe.each([1])('suite', () => {});\n",
                "src/__tests__/helper.js": "export function makeProps() { return {}; }\n",
                "src/__tests__/setup.js": "import { cleanup } from '@testing-library/react';\n",
                "src/__tests__/plain-helper.js": "function test(value) { return value; }\n",
                "src/__tests__/nested/utils.js": "export const noop = () => {};\n",
                "e2e/flow.test.ts": "test('flow', () => {});\n",
                "src/playwright/flow.spec.ts": "test('flow', () => {});\n",
                "src/__mocks__/thing.js": "export default {};\n",
            }
            for rel, content in files.items():
                path = root / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            selected = tools.runnable_test_files(root)
            self.assertEqual(
                set(selected),
                {
                    "src/App.test.jsx",
                    "src/__tests__/Header.jsx",
                    "src/__tests__/named.test.jsx",
                    "src/__tests__/uses-each.js",
                },
            )
            self.assertFalse(tools.declares_tests(root, "src/__tests__/helper.js"))
            self.assertTrue(tools.declares_tests(root, "src/__tests__/Header.jsx"))


class SliceLoopTests(unittest.TestCase):
    def test_filtered_slice_with_no_tests_is_skipped_then_next_slice_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed_test_project(root, count=3)
            state: dict = {
                "test_result": lambda cmd, extra: (
                    {
                        "exit_code": 1,
                        "stdout": "No test files found, exiting with code 1\n",
                        "stderr": "",
                        "duration_ms": 5,
                    }
                    if extra and "t0.test.jsx" in extra[0]
                    else {"exit_code": 0, "stdout": "passed\n", "stderr": "", "duration_ms": 5}
                )
            }
            client = FakeClient([])
            code = run_agent_with(root, args_for(slice_size=2), client, state)
            self.assertEqual(code, 0)
            test_commands = [
                (cmd, extra) for cmd, extra in state["commands"] if cmd == "npm test"
            ]
            self.assertEqual(
                test_commands,
                [
                    ("npm test", ["src/t0.test.jsx", "src/t1.test.jsx"]),
                    ("npm test", ["src/t2.test.jsx"]),
                ],
            )
            self.assertEqual(client.chat.completions.calls, [])
            ckpt = json.loads(
                (root / "runs" / "sample" / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "complete")
            self.assertEqual(ckpt["slice_index"], 2)
            self.assertFalse(ckpt["pending_test"])
            trace = (root / "runs" / "sample" / "trace.jsonl").read_text(encoding="utf-8")
            self.assertIn("collected no tests; advancing", trace)

    def test_all_empty_filtered_slices_are_blocked_at_the_last_slice(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed_test_project(root, count=3)
            empty = {
                "exit_code": 1,
                "stdout": "No test files found, exiting with code 1\n",
                "stderr": "",
                "duration_ms": 5,
            }
            client = FakeClient([])
            code = run_agent_with(
                root, args_for(slice_size=2), client, {"test_result": empty}
            )
            self.assertEqual(code, 1)
            self.assertEqual(client.chat.completions.calls, [])
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "test_blocked")
            self.assertTrue(ckpt["pending_test"])
            self.assertEqual(ckpt["slice_index"], 1)
            self.assertFalse(ckpt["observed_tests"])
            trace = (run_dir / "trace.jsonl").read_text(encoding="utf-8")
            self.assertIn("Slice 1/2 collected no tests; advancing", trace)
            self.assertIn("Test command timed out or could not start", trace)

    def test_empty_last_slice_is_skipped_after_an_earlier_slice_passed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed_test_project(root, count=3)
            state: dict = {
                "test_result": lambda cmd, extra: (
                    {"exit_code": 0, "stdout": "passed\n", "stderr": "", "duration_ms": 5}
                    if extra and len(extra) == 2
                    else {
                        "exit_code": 1,
                        "stdout": "No test files found, exiting with code 1\n",
                        "stderr": "",
                        "duration_ms": 5,
                    }
                )
            }
            client = FakeClient([])
            code = run_agent_with(root, args_for(slice_size=2), client, state)
            self.assertEqual(code, 0)
            self.assertEqual(client.chat.completions.calls, [])
            ckpt = json.loads(
                (root / "runs" / "sample" / "checkpoint.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(ckpt["phase"], "complete")
            self.assertEqual(ckpt["slice_index"], 2)
            self.assertTrue(ckpt["observed_tests"])
            trace = (root / "runs" / "sample" / "trace.jsonl").read_text(
                encoding="utf-8"
            )
            self.assertIn("Slice 2/2 collected no tests; advancing", trace)

    def test_unfiltered_empty_suite_is_blocked_as_runner(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed_test_project(root, count=1)
            state: dict = {
                "test_result": {
                    "exit_code": 1,
                    "stdout": "No tests found, exiting with code 1\n",
                    "stderr": "",
                    "duration_ms": 5,
                }
            }
            client = FakeClient([])
            code = run_agent_with(root, args_for(), client, state)
            self.assertEqual(code, 1)
            self.assertEqual(client.chat.completions.calls, [])
            ckpt = json.loads(
                (root / "runs" / "sample" / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "test_blocked")
            self.assertTrue(ckpt["pending_test"])
            trace = (root / "runs" / "sample" / "trace.jsonl").read_text(encoding="utf-8")
            self.assertIn("Test command timed out or could not start", trace)

    def test_empty_slice_with_pending_edits_blocks_and_rolls_back(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            seed_test_project(root, count=3)
            edit_json = json.dumps(
                {
                    "analysis": "fix",
                    "edits": [
                        {
                            "path": "src/App.jsx",
                            "old_text": "<p>Hello</p>",
                            "new_text": "<p>Hi</p>",
                        }
                    ],
                    "confidence": 0.9,
                }
            )
            calls = {"tests": 0}

            def test_result(cmd, extra):
                calls["tests"] += 1
                if calls["tests"] == 1:
                    return {
                        "exit_code": 1,
                        "stdout": "AssertionError: boom\n",
                        "stderr": "",
                        "duration_ms": 5,
                    }
                return {
                    "exit_code": 1,
                    "stdout": "No test files found, exiting with code 1\n",
                    "stderr": "",
                    "duration_ms": 5,
                }

            client = FakeClient([make_completion(edit_json)])
            code = run_agent_with(
                root,
                args_for(slice_size=2),
                client,
                {"test_result": test_result},
            )
            self.assertEqual(code, 1)
            self.assertEqual(len(client.chat.completions.calls), 1)
            workspace = root / "runs" / "sample" / "workspace"
            self.assertEqual(
                (workspace / "src" / "App.jsx").read_text(encoding="utf-8"),
                APP_SOURCE,
            )
            self.assertFalse((root / "runs" / "sample" / "repair-backup").exists())
            ckpt = json.loads(
                (root / "runs" / "sample" / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertEqual(ckpt["phase"], "test_blocked")
            self.assertFalse(ckpt["repair_validation_pending"])
            self.assertFalse(ckpt["rollback_pending"])


class RepairBudgetTests(unittest.TestCase):
    def test_repair_model_time_shares_one_budget_per_test_loop(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            workspace = Path(temp) / "workspace"
            (workspace / "src").mkdir(parents=True)
            (workspace / "src" / "App.jsx").write_text(
                "export default function App() {\n"
                "  return <p>line1</p>;\n"
                "}\n"
                "// line2\n",
                encoding="utf-8",
            )
            (workspace / "src" / "App.test.jsx").write_text(TEST_SOURCE, encoding="utf-8")
            logger = RecordingLogger()
            repair = agent._RepairTransaction(
                workspace, logger, Path(temp) / "repair-backup"
            )
            cfg = make_config(
                Path(temp),
                max_attempts=5,
                model_deadline_seconds=900,
                repair_deadline_seconds=100,
            )
            clock = [1000.0]
            requests: list[tuple[int, float | None]] = []

            def fake_monotonic() -> float:
                return clock[0]

            def fake_run_tests(*args, **kwargs):
                # Test execution time must not consume the repair model budget.
                clock[0] += 80.0
                return {
                    "command": "npm test",
                    "cwd": str(workspace),
                    "exit_code": 1,
                    "stdout": "AssertionError: still failing\n",
                    "stderr": "",
                    "duration_ms": 5,
                }

            def fake_request(
                client,
                config,
                task_description,
                failure,
                candidates,
                logger,
                attempt,
                project=None,
                health=None,
                budget_seconds=None,
            ):
                requests.append((attempt, budget_seconds))
                clock[0] += 60.0
                old = f"line{attempt}"
                return (
                    agent.ModelResponse(
                        analysis="fix",
                        edits=[
                            agent.Edit(
                                path="src/App.jsx",
                                old_text=old,
                                new_text=f"{old} fixed",
                            )
                        ],
                        confidence=0.9,
                    ),
                    (10, 5, 0),
                    60_000,
                    "fake-primary",
                )

            with patch.object(agent.time, "monotonic", side_effect=fake_monotonic), \
                 patch.object(agent, "run_tests", side_effect=fake_run_tests), \
                 patch.object(agent, "_request_edit", side_effect=fake_request):
                code = agent._run_test_loop(
                    args_for(),
                    cfg,
                    workspace,
                    logger,
                    FakeClient([]),
                    {},
                    "Fix the app",
                    0,
                    repair,
                )
            self.assertEqual(code, 1)
            self.assertEqual(requests, [(1, 100.0), (2, 40.0)])
            self.assertIn(
                "Repair stage budget is exhausted; resume or use --reset-run",
                logger.messages("FAILED"),
            )
            budget_errors = [
                kwargs.get("error", "")
                for stage, _, kwargs in logger.events
                if stage == "FAILED"
            ]
            self.assertTrue(
                any(
                    "100s stage budget across 2 completed attempt(s)" in error
                    for error in budget_errors
                ),
                budget_errors,
            )


class ActiveElapsedTests(unittest.TestCase):
    def test_summary_excludes_downtime_between_segments(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            task = make_task(
                root,
                {
                    "src/App.jsx": APP_SOURCE,
                    "src/App.test.jsx": TEST_SOURCE,
                    "package.json": PACKAGE_JSON,
                },
            )
            run_dir = root / "runs" / "sample"
            workspace = run_dir / "workspace"
            workspace.parent.mkdir(parents=True, exist_ok=True)
            (workspace / "src").mkdir(parents=True)
            (workspace / "src" / "App.jsx").write_text(APP_SOURCE, encoding="utf-8")
            (workspace / "src" / "App.test.jsx").write_text(TEST_SOURCE, encoding="utf-8")
            (workspace / "package.json").write_text(PACKAGE_JSON, encoding="utf-8")
            checkpoint = RunCheckpoint.create(run_dir / "checkpoint.json", task)
            checkpoint.update(
                phase="complete",
                active_seconds=100.0,
                started_at=time.time() - 3600.0,
            )
            client = FakeClient([])
            code = run_agent_with(root, args_for(resume=True), client, {})
            self.assertEqual(code, 0)
            events = [
                json.loads(line)
                for line in (run_dir / "trace.jsonl").read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            summary = [event for event in events if event["stage"] == "SUMMARY"][-1]
            self.assertEqual(summary["exit_code"], 0)
            self.assertGreaterEqual(summary["duration_ms"], 100_000)
            self.assertLess(summary["duration_ms"], 120_000)
            self.assertNotIn("3600", summary["message"])
            saved = json.loads((run_dir / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(saved["active_seconds"], 100.0)
            self.assertLess(saved["active_seconds"], 120.0)


if __name__ == "__main__":
    unittest.main()
