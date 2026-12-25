"""Generation checkpoint, resume, and prompt-accuracy tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
from tests.test_support import (
    FakeClient,
    args_for,
    make_completion,
    make_task,
    run_agent_with,
)


APP_SOURCE = "export default function App(){return <p>Hello</p>}\n"
PACKAGE_JSON = json.dumps({"name": "x", "scripts": {"test": "vitest run"}}) + "\n"


def generation_completion(path: str, marker: str):
    content = (
        "import App from './App.jsx';\n"
        f"// {marker}\n"
        "test('renders', () => { expect(App).toBeTruthy(); });\n"
    )
    payload = json.dumps(
        {
            "analysis": "generated",
            "files": [{"path": path, "content": content}],
        }
    )
    return make_completion(payload, input_tokens=100, output_tokens=50)


def generation_files(marker: str) -> dict[str, str]:
    return {
        "src/App.jsx": APP_SOURCE,
        "package.json": PACKAGE_JSON,
    }


class GenerationTests(unittest.TestCase):
    def test_generation_completion_is_checkpointed(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_task(root, generation_files("gen"))
            client = FakeClient([generation_completion("src/App.test.jsx", "basic")])
            state: dict = {}
            code = run_agent_with(
                root,
                args_for(generate_tests=True, spec="Show Hello", fix_generated=True),
                client,
                state,
            )
            self.assertEqual(code, 0)
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertTrue(ckpt["generation_done"])
            self.assertTrue(ckpt["generation_requested"])
            self.assertFalse(ckpt.get("pending_generated_files"))
            self.assertIn("Show Hello", str(ckpt.get("task_description")))
            self.assertEqual(ckpt["tokens_used"], 150)
            self.assertTrue(
                (run_dir / "workspace" / "src" / "App.test.jsx").is_file()
            )

    def test_resume_after_failed_repair_skips_completed_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_task(root, generation_files("gen"))
            no_edit = json.dumps({"analysis": "none", "edits": []})
            fail = {
                "exit_code": 1,
                "stdout": "AssertionError: expected Hello\n",
                "stderr": "",
                "duration_ms": 5,
            }
            client = FakeClient(
                [
                    generation_completion("src/App.test.jsx", "basic"),
                    make_completion(no_edit, input_tokens=100, output_tokens=50),
                ]
            )
            code = run_agent_with(
                root,
                args_for(
                    generate_tests=True,
                    spec="Show Hello",
                    fix_generated=True,
                    max_attempts=1,
                ),
                client,
                {"test_result": fail},
            )
            self.assertEqual(code, 1)
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertTrue(ckpt["generation_done"])
            client2 = FakeClient([])
            code = run_agent_with(
                root, args_for(resume=True), client2, {}
            )
            self.assertEqual(code, 0)
            self.assertEqual(client2.chat.completions.calls, [])
            trace = (run_dir / "trace.jsonl").read_text(encoding="utf-8")
            self.assertIn("Skipping completed test generation", trace)

    def test_pending_generated_response_is_reused_after_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_task(root, generation_files("gen"))
            client = FakeClient([generation_completion("src/App.test.jsx", "basic")])
            real_create = agent.create_test_files
            calls = {"count": 0}

            def flaky_create(workspace, files):
                calls["count"] += 1
                if calls["count"] == 1:
                    raise OSError("simulated write failure")
                return real_create(workspace, files)

            with patch.object(agent, "create_test_files", side_effect=flaky_create):
                code = run_agent_with(
                    root,
                    args_for(
                        generate_tests=True,
                        spec="Show Hello",
                        fix_generated=True,
                    ),
                    client,
                    {},
                )
            self.assertEqual(code, 1)
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertTrue(ckpt.get("pending_generated_files"))
            self.assertEqual(ckpt["tokens_used"], 150)
            client2 = FakeClient([])
            code = run_agent_with(
                root,
                args_for(
                    resume=True,
                    generate_tests=True,
                    spec="Show Hello",
                    fix_generated=True,
                ),
                client2,
                {},
            )
            self.assertEqual(code, 0)
            self.assertEqual(client2.chat.completions.calls, [])
            self.assertTrue(
                (run_dir / "workspace" / "src" / "App.test.jsx").is_file()
            )
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertFalse(ckpt.get("pending_generated_files"))
            self.assertEqual(ckpt["tokens_used"], 150)

    def test_added_generation_on_resume_updates_task_description(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_task(
                root,
                {
                    "src/App.jsx": APP_SOURCE,
                    "src/App.test.jsx": (
                        "import App from './App.jsx';\n"
                        "test('x', () => { expect(App).toBeTruthy(); });\n"
                    ),
                    "package.json": PACKAGE_JSON,
                },
            )
            fail = {
                "exit_code": 1,
                "stdout": "AssertionError: failing\n",
                "stderr": "",
                "duration_ms": 5,
            }
            no_edit = json.dumps({"analysis": "none", "edits": []})
            client = FakeClient([make_completion(no_edit)])
            code = run_agent_with(
                root,
                args_for(max_attempts=1),
                client,
                {"test_result": fail},
            )
            self.assertEqual(code, 1)
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertIn(
                "Fix the failing frontend", str(ckpt.get("task_description"))
            )
            client2 = FakeClient(
                [generation_completion("src/Generated.test.jsx", "old spec")]
            )
            code = run_agent_with(
                root,
                args_for(
                    resume=True,
                    generate_tests=True,
                    spec="Show Hello",
                    fix_generated=True,
                ),
                client2,
                {},
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(client2.chat.completions.calls), 1)
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertIn("Show Hello", str(ckpt.get("task_description")))
            generated = run_dir / "workspace" / "src" / "Generated.test.jsx"
            self.assertTrue(generated.is_file())
            self.assertIn("old spec", generated.read_text(encoding="utf-8"))

    def test_new_spec_discards_old_pending_generation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            make_task(root, generation_files("gen"))
            client = FakeClient(
                [generation_completion("src/Generated.test.jsx", "old spec")]
            )

            def fail_write(workspace, files):
                raise OSError("simulated write failure")

            with patch.object(agent, "create_test_files", side_effect=fail_write):
                code = run_agent_with(
                    root,
                    args_for(
                        generate_tests=True,
                        spec="Old spec",
                        fix_generated=True,
                    ),
                    client,
                    {},
                )
            self.assertEqual(code, 1)
            run_dir = root / "runs" / "sample"
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertTrue(ckpt.get("pending_generated_files"))
            self.assertIn("Old spec", str(ckpt.get("task_description")))
            client2 = FakeClient(
                [generation_completion("src/Generated.test.jsx", "new spec")]
            )
            code = run_agent_with(
                root,
                args_for(
                    resume=True,
                    generate_tests=True,
                    spec="New spec",
                    fix_generated=True,
                ),
                client2,
                {},
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(client2.chat.completions.calls), 1)
            ckpt = json.loads(
                (run_dir / "checkpoint.json").read_text(encoding="utf-8")
            )
            self.assertIn("New spec", str(ckpt.get("task_description")))
            generated = run_dir / "workspace" / "src" / "Generated.test.jsx"
            self.assertIn("new spec", generated.read_text(encoding="utf-8"))
            trace = (run_dir / "trace.jsonl").read_text(encoding="utf-8")
            self.assertIn(
                "Discarded a pending generation response for the previous specification",
                trace,
            )

    def test_generation_prompt_requires_explicit_jest_dom_import(self) -> None:
        from prompts import GENERATION_PROMPT

        self.assertIn(
            "import the runner-specific jest-dom module in each generated test file",
            GENERATION_PROMPT,
        )
        self.assertNotIn(
            "unless the supplied setup file already imports it",
            GENERATION_PROMPT,
        )


if __name__ == "__main__":
    unittest.main()
