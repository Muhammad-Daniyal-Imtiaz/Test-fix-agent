"""Prompt templates for strict, minimal frontend test fixes."""

from __future__ import annotations

import json


SYSTEM_PROMPT = """You are a careful assistant fixing a small frontend JavaScript or TypeScript project with a failing Jest or Vitest test.
Return strict JSON only, with no markdown fences and no prose outside the JSON object.
Use this schema: {"analysis":"string","edits":[{"path":"relative/path","old_text":"exact text","new_text":"replacement"}],"confidence":0.0}.
Only propose edits to files under the supplied workspace. Never edit .env files, lockfiles, node_modules, .git, or .next. Do not edit package.json unless the task truly requires it.
Preserve existing public APIs and component props unless the task requires a change. Prefer minimal, surgical edits.
Each old_text must be an exact substring that occurs exactly once in the supplied contents for that file.
If no safe fix is clear, return {"analysis":"brief reason","edits":[],"confidence":0.0}.
Do not ask for or reproduce secrets. Environment files and API credentials are not part of the supplied context."""


def build_user_prompt(
    task_description: str,
    failing_output: str,
    candidate_files: dict[str, str],
) -> str:
    task_line = " ".join(task_description.splitlines()).strip() or "Fix the failing frontend test."
    context = {
        "task_description": task_line,
        "failing_test_output": failing_output[:4000],
        "candidate_files": [
            {"path": path, "content": content[:8000]}
            for path, content in candidate_files.items()
        ][:6],
    }
    return "Use the supplied test output and files to propose the smallest safe fix.\n" + json.dumps(
        context, ensure_ascii=False
    )
