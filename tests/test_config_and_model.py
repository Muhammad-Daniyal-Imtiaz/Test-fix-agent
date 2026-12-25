"""Model overrides, output-cap handling, and stage-budget policy tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import agent
import config
from tests.test_support import (
    FakeClient,
    RecordingHealth,
    RecordingLogger,
    args_for,
    make_completion,
    make_config,
)


def _parse_json(completion, content):
    return json.loads(content)


class ConfigAndOverrideTests(unittest.TestCase):
    def test_load_config_defaults_generation_cap_to_32000(self) -> None:
        env = {
            "OPENAI_API_KEY": "test-secret-value",
            "OPENAI_BASE_URL": "https://example.invalid/v1",
            "MODEL": "fake/primary",
        }
        with patch.dict(os.environ, env, clear=True), \
             patch.object(config, "dotenv_values", return_value={}), \
             patch.object(config, "load_dotenv"):
            cfg = config.load_config()
        self.assertEqual(cfg.max_output_tokens, 32_000)
        self.assertEqual(cfg.model_deadline_seconds, 900)
        self.assertEqual(cfg.repair_deadline_seconds, 300)

    def test_load_config_accepts_lower_cap_and_rejects_over_limit(self) -> None:
        base_env = {
            "OPENAI_API_KEY": "test-secret-value",
            "OPENAI_BASE_URL": "https://example.invalid/v1",
            "MODEL": "fake/primary",
        }
        with patch.dict(os.environ, {**base_env, "MODEL_MAX_OUTPUT_TOKENS": "4096"}, clear=True), \
             patch.object(config, "dotenv_values", return_value={}), \
             patch.object(config, "load_dotenv"):
            self.assertEqual(config.load_config().max_output_tokens, 4096)
        with patch.dict(os.environ, {**base_env, "MODEL_MAX_OUTPUT_TOKENS": "32001"}, clear=True), \
             patch.object(config, "dotenv_values", return_value={}), \
             patch.object(config, "load_dotenv"):
            with self.assertRaisesRegex(ValueError, "32000 or less"):
                config.load_config()

    def test_pinned_model_drops_inherited_fallbacks(self) -> None:
        base = make_config(
            Path("."),
            model="env/primary",
            model_fallbacks=("env/one", "env/two"),
        )
        cfg = agent._apply_overrides(base, args_for(model="  pinned/model  "))
        self.assertEqual(cfg.model, "pinned/model")
        self.assertEqual(cfg.model_fallbacks, ())

    def test_pin_keeps_only_explicit_non_duplicate_fallbacks(self) -> None:
        base = make_config(
            Path("."),
            model="env/primary",
            model_fallbacks=("env/one", "env/two"),
        )
        cfg = agent._apply_overrides(
            base,
            args_for(
                model="pinned/model",
                fallback=[" fb/one ", "pinned/model", "fb/one", "fb/two"],
            ),
        )
        self.assertEqual(cfg.model, "pinned/model")
        self.assertEqual(cfg.model_fallbacks, ("fb/one", "fb/two"))

    def test_fallback_override_without_pin_keeps_primary(self) -> None:
        base = make_config(
            Path("."),
            model="env/primary",
            model_fallbacks=("env/one", "env/two"),
        )
        cfg = agent._apply_overrides(
            base, args_for(fallback=["fb/one", "fb/two", "fb/one"])
        )
        self.assertEqual(cfg.model, "env/primary")
        self.assertEqual(cfg.model_fallbacks, ("fb/one", "fb/two"))

    def test_no_overrides_keep_configured_chain(self) -> None:
        base = make_config(
            Path("."),
            model="env/primary",
            model_fallbacks=("env/one", "env/two"),
        )
        cfg = agent._apply_overrides(base, args_for())
        self.assertEqual(cfg.model, "env/primary")
        self.assertEqual(cfg.model_fallbacks, ("env/one", "env/two"))

    def test_deadline_override_and_validation(self) -> None:
        base = make_config(Path("."), model_deadline_seconds=900)
        cfg = agent._apply_overrides(base, args_for(model_deadline_seconds=1200))
        self.assertEqual(cfg.model_deadline_seconds, 1200)
        with self.assertRaisesRegex(ValueError, "at least 1"):
            agent._apply_overrides(base, args_for(model_deadline_seconds=0))

    def test_single_model_receives_full_stage_budget(self) -> None:
        self.assertEqual(agent._attempt_deadline(900.0, 0.0, 0, 0), 900.0)


class OutputCapTests(unittest.TestCase):
    def test_generation_uses_32000_cap_and_logs_chars_per_token(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=32_000)
        logger = RecordingLogger()
        health = RecordingHealth()
        client = FakeClient(
            [make_completion('{"ok": true}', output_tokens=100, input_tokens=10)]
        )
        parsed, _, _, served = agent._create_completion(
            client,
            cfg,
            logger,
            [{"role": "user", "content": "x"}],
            "Generation",
            _parse_json,
            health=health,
        )
        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(served, "fake-primary")
        self.assertEqual(client.chat.completions.calls[0]["max_tokens"], 32_000)
        self.assertEqual(health.successes, ["fake-primary"])
        self.assertEqual(health.failures, [])
        model_logs = "\n".join(logger.messages("MODEL"))
        self.assertIn("produced 12 content chars from 100 output tokens", model_logs)
        self.assertIn("finish_reason=stop", model_logs)

    def test_truncated_generation_is_retried_with_doubled_cap(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=1000)
        logger = RecordingLogger()
        health = RecordingHealth()
        client = FakeClient(
            [
                make_completion("", finish_reason="length", output_tokens=1000),
                make_completion('{"ok": true}', output_tokens=10),
            ]
        )
        with patch.object(agent.time, "sleep", return_value=None):
            parsed, _, _, _ = agent._create_completion(
                client,
                cfg,
                logger,
                [],
                "Generation",
                _parse_json,
                health=health,
            )
        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(
            [call["max_tokens"] for call in client.chat.completions.calls],
            [1000, 2000],
        )
        self.assertEqual(health.successes, ["fake-primary"])
        self.assertEqual(health.failures, [])
        retry_logs = "\n".join(logger.messages("RETRY"))
        self.assertIn("retrying at 2000 tokens", retry_logs)

    def test_truncated_generation_exhaustion_reports_output_cap_hint(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=1000)
        logger = RecordingLogger()
        health = RecordingHealth()
        client = FakeClient(
            [
                make_completion("", finish_reason="length", output_tokens=1000),
                make_completion("", finish_reason="length", output_tokens=2000),
                make_completion("", finish_reason="length", output_tokens=4000),
            ]
        )
        with patch.object(agent.time, "sleep", return_value=None), \
             self.assertRaises(agent.ModelUnavailableError) as caught:
            agent._create_completion(
                client,
                cfg,
                logger,
                [],
                "Generation",
                _parse_json,
                health=health,
            )
        self.assertEqual(
            [call["max_tokens"] for call in client.chat.completions.calls],
            [1000, 2000, 4000],
        )
        message = str(caught.exception)
        self.assertIn("4000-token cap", message)
        self.assertIn("MODEL_MAX_OUTPUT_TOKENS up to 32000", message)
        self.assertEqual(health.failures, [])

    def test_truncation_at_global_max_reports_maximum_hint(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=32_000)
        logger = RecordingLogger()
        client = FakeClient(
            [make_completion("", finish_reason="length", output_tokens=32000)]
        )
        with self.assertRaises(agent.ModelUnavailableError) as caught:
            agent._create_completion(
                client, cfg, logger, [], "Generation", _parse_json
            )
        self.assertEqual(
            [call["max_tokens"] for call in client.chat.completions.calls],
            [32_000],
        )
        message = str(caught.exception)
        self.assertIn("32000-token cap", message)
        self.assertIn("already the maximum", message)

    def test_repair_cap_starts_at_2048_and_doubles_on_truncation(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=32_000)
        logger = RecordingLogger()
        health = RecordingHealth()
        client = FakeClient(
            [
                make_completion("", finish_reason="length", output_tokens=2048),
                make_completion("", finish_reason="length", output_tokens=4096),
                make_completion("", finish_reason="length", output_tokens=8192),
            ]
        )
        with patch.object(agent.time, "sleep", return_value=None), \
             self.assertRaises(agent.ModelUnavailableError) as caught:
            agent._create_completion(
                client,
                cfg,
                logger,
                [],
                "Repair",
                _parse_json,
                health=health,
            )
        self.assertEqual(
            [call["max_tokens"] for call in client.chat.completions.calls],
            [2048, 4096, 8192],
        )
        message = str(caught.exception)
        self.assertIn("8192-token repair cap", message)
        self.assertIn("start at 2048 tokens", message)
        self.assertIn("2 retry rounds", message)
        self.assertIn("ceiling 8192", message)
        self.assertIn("reduce hidden reasoning", message)
        self.assertNotIn("REPAIR_DEADLINE_SECONDS", message)
        self.assertEqual(health.failures, [])

    def test_lower_repair_cap_reports_its_own_ceiling(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=512)
        logger = RecordingLogger()
        health = RecordingHealth()
        client = FakeClient(
            [
                make_completion("", finish_reason="length", output_tokens=512),
                make_completion("", finish_reason="length", output_tokens=1024),
                make_completion("", finish_reason="length", output_tokens=2048),
            ]
        )
        with patch.object(agent.time, "sleep", return_value=None), \
             self.assertRaises(agent.ModelUnavailableError) as caught:
            agent._create_completion(
                client,
                cfg,
                logger,
                [],
                "Repair",
                _parse_json,
                health=health,
            )
        self.assertEqual(
            [call["max_tokens"] for call in client.chat.completions.calls],
            [512, 1024, 2048],
        )
        message = str(caught.exception)
        self.assertIn("2048-token repair cap", message)
        self.assertIn("start at 512 tokens", message)
        self.assertIn("ceiling 2048", message)
        self.assertEqual(health.failures, [])

    def test_repair_cap_does_not_exceed_global_limit(self) -> None:
        cfg = make_config(Path("."), max_output_tokens=512)
        logger = RecordingLogger()
        client = FakeClient(
            [
                make_completion("", finish_reason="length", output_tokens=512),
                make_completion('{"ok": true}', output_tokens=10),
            ]
        )
        with patch.object(agent.time, "sleep", return_value=None):
            parsed, _, _, _ = agent._create_completion(
                client, cfg, logger, [], "Repair", _parse_json
            )
        self.assertEqual(parsed, {"ok": True})
        self.assertEqual(
            [call["max_tokens"] for call in client.chat.completions.calls],
            [512, 1024],
        )


class StageBudgetTests(unittest.TestCase):
    def test_repair_stage_budget_is_capped_by_generation_deadline(self) -> None:
        cfg = make_config(
            Path("."), model_deadline_seconds=200, repair_deadline_seconds=300
        )
        self.assertEqual(agent._stage_deadline(cfg, "Repair"), 200.0)
        self.assertEqual(agent._stage_deadline(cfg, "Generation"), 200.0)
        cfg = make_config(
            Path("."), model_deadline_seconds=900, repair_deadline_seconds=300
        )
        self.assertEqual(agent._stage_deadline(cfg, "Repair"), 300.0)
        self.assertEqual(agent._stage_deadline(cfg, "Generation"), 900.0)

    def test_explicit_budget_overrides_stage_deadline(self) -> None:
        cfg = make_config(Path("."), model_deadline_seconds=900)
        logger = RecordingLogger()
        client = FakeClient(
            [make_completion('{"ok": true}', output_tokens=10)]
        )
        agent._create_completion(
            client,
            cfg,
            logger,
            [],
            "Repair",
            _parse_json,
            budget_seconds=42.0,
        )
        self.assertTrue(
            any("stage budget 42s" in message for message in logger.messages("MODEL")),
            logger.messages("MODEL"),
        )


if __name__ == "__main__":
    unittest.main()
