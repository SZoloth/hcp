from __future__ import annotations

import os
import unittest
from unittest import mock

from hcp.adapters import _common


class ModelWindow(unittest.TestCase):
    def test_claude_windows_follow_the_parsed_version(self):
        for model, size in (
            ("claude-4.5-sonnet", 200_000), ("claude-sonnet-4-5-20250929", 200_000), ("claude-3-5-sonnet", 200_000),
            ("claude-3-5-sonnet-20241022", 200_000), ("claude-3-7-sonnet-20250219", 200_000),
            ("claude-opus-4-5", 200_000), ("claude-sonnet-4-20250514", 200_000), ("claude-opus-4-20250514", 200_000),
            ("claude-haiku-4-5", 200_000), ("claude-3-opus-20240229", 200_000), ("anthropic.Claude-opus", 200_000),
            ("claude-sonnet-4-6", 1_000_000), ("claude-opus-4-6", 1_000_000), ("claude-4.6-opus", 1_000_000),
            ("claude-opus-4-6-20260101", 1_000_000), ("claude-opus-5-5", 1_000_000), ("claude-sonnet-5-5", 1_000_000),
            ("claude-haiku-5-5", 1_000_000), ("claude-5.5-sonnet", 1_000_000), ("anthropic.Claude-Sonnet-5", 1_000_000),
            ("us.anthropic.claude-opus-5-5-v1:0", 1_000_000),
        ):
            with self.subTest(model=model):
                self.assertEqual(_common.model_window(model), size)

    def test_other_families_and_unknown_models(self):
        self.assertEqual(_common.model_window("gpt-5-codex"), 400_000)
        self.assertEqual(_common.model_window("gemini-2.5-pro"), 1_048_576)
        for model in ("auto", "", "llama-3"):
            self.assertIsNone(_common.model_window(model))

    def test_override_wins_in_known_window_only(self):
        with mock.patch.dict(os.environ, {"HCP_CONTEXT_WINDOW": "777"}):
            self.assertEqual(_common.known_window("claude-opus-5-5"), 777)
            self.assertEqual(_common.known_window("llama-3"), 777)
            self.assertEqual(_common.model_window("claude-opus-5-5"), 1_000_000)


if __name__ == "__main__":
    unittest.main()
