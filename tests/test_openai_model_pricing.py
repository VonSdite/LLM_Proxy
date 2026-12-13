from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.services.openai_model_pricing import estimate_openai_request_cost_usd


class OpenAIModelPricingTests(unittest.TestCase):
    def test_new_models_and_unverified_aliases(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 100_000,
            "completion_tokens": 10_000,
            "cache_read_input_tokens": 20_000,
            "cache_creation_input_tokens": 0,
        }
        for model, expected in (
            ("gpt-6-cyber", 2.64),
            ("gpt-6-rosalind", 1.32),
            ("gpt-6.2-astra-law", 1.048),
            ("gpt-6.3-astra-healthcare", 1.048),
            ("gpt-6-astra-law", 1.32),
            ("gpt-rosalind-research", 0.66),
            ("gpt-rosalind-discovery", 0.66),
            ("gpt-5.4-mini", 0.1065),
            ("gpt-5.4-nano", 0.0289),
        ):
            with self.subTest(model=model):
                self.assertAlmostEqual(expected, estimate_openai_request_cost_usd(model, usage))
        for model in ("gpt-daybreak-blue-latest", "gpt-daybreak-red-latest"):
            self.assertIsNone(estimate_openai_request_cost_usd(model, usage))
        self.assertAlmostEqual(
            12.78, estimate_openai_request_cost_usd("gpt-6-cyber", {**usage, "prompt_tokens": 300_000})
        )
        self.assertIsNone(estimate_openai_request_cost_usd("gpt-6-cyber", {**usage, "service_tier": "fast"}))
        self.assertIsNone(
            estimate_openai_request_cost_usd("gpt-5.5-cyber", {**usage, "cache_creation_input_tokens": 10_000})
        )
        self.assertAlmostEqual(
            0.267,
            estimate_openai_request_cost_usd("gpt-6.1-sol", {**usage, "cache_creation_input_tokens": 10_000}),
        )
        self.assertAlmostEqual(
            2.69,
            estimate_openai_request_cost_usd(
                "gpt-6-astra", {**usage, "service_tier": "fast", "cache_creation_input_tokens": 10_000}
            ),
        )

    def test_estimates_each_model_with_its_own_long_context_prices(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 1_000_000,
            "completion_tokens": 100_000,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }

        self.assertAlmostEqual(27.5, estimate_openai_request_cost_usd("gpt-6-astra", usage) or 0)
        self.assertAlmostEqual(5.5, estimate_openai_request_cost_usd("gpt-6.1-sol", usage) or 0)
        self.assertAlmostEqual(2.75, estimate_openai_request_cost_usd("gpt-6.1-terra", usage) or 0)
        self.assertAlmostEqual(5.5, estimate_openai_request_cost_usd("gpt-6-sol", usage) or 0)
        self.assertAlmostEqual(0.275, estimate_openai_request_cost_usd("gpt-6-luna", usage) or 0)
        self.assertAlmostEqual(14.5, estimate_openai_request_cost_usd("gpt-5.6-sol", usage) or 0)
        self.assertAlmostEqual(5.8, estimate_openai_request_cost_usd("gpt-5.6-terra", usage) or 0)
        self.assertAlmostEqual(0.58, estimate_openai_request_cost_usd("gpt-5.6-luna", usage) or 0)
        self.assertAlmostEqual(3.15, estimate_openai_request_cost_usd("gpt-5.3-codex", usage) or 0)
        self.assertAlmostEqual(14.5, estimate_openai_request_cost_usd("gpt-5.5", usage) or 0)
        self.assertAlmostEqual(87.0, estimate_openai_request_cost_usd("gpt-5.5-pro", usage) or 0)
        self.assertAlmostEqual(7.25, estimate_openai_request_cost_usd("gpt-5.4", usage) or 0)
        self.assertAlmostEqual(87.0, estimate_openai_request_cost_usd("gpt-5.4-pro", usage) or 0)

    def test_estimates_each_model_with_its_own_short_context_prices(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 100_000,
            "completion_tokens": 10_000,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }

        self.assertAlmostEqual(1.5, estimate_openai_request_cost_usd("gpt-6-astra", usage) or 0)
        self.assertAlmostEqual(0.3, estimate_openai_request_cost_usd("gpt-6.1-sol", usage) or 0)
        self.assertAlmostEqual(0.15, estimate_openai_request_cost_usd("gpt-6.1-terra", usage) or 0)
        self.assertAlmostEqual(0.3, estimate_openai_request_cost_usd("gpt-6-sol", usage) or 0)
        self.assertAlmostEqual(0.015, estimate_openai_request_cost_usd("gpt-6-luna", usage) or 0)
        self.assertAlmostEqual(0.6, estimate_openai_request_cost_usd("gpt-5.6", usage) or 0)
        self.assertAlmostEqual(0.8, estimate_openai_request_cost_usd("gpt-5.6-sol", usage) or 0)
        self.assertAlmostEqual(0.32, estimate_openai_request_cost_usd("gpt-5.6-terra", usage) or 0)
        self.assertAlmostEqual(0.032, estimate_openai_request_cost_usd("gpt-5.6-luna", usage) or 0)
        self.assertAlmostEqual(0.315, estimate_openai_request_cost_usd("gpt-5.3-codex", usage) or 0)
        self.assertAlmostEqual(0.8, estimate_openai_request_cost_usd("gpt-5.5", usage) or 0)
        self.assertAlmostEqual(4.8, estimate_openai_request_cost_usd("gpt-5.5-pro", usage) or 0)
        self.assertAlmostEqual(0.4, estimate_openai_request_cost_usd("gpt-5.4", usage) or 0)
        self.assertAlmostEqual(4.8, estimate_openai_request_cost_usd("gpt-5.4-pro", usage) or 0)
        self.assertAlmostEqual(2.0, estimate_openai_request_cost_usd("gpt-5.6-cyber", usage) or 0)
        self.assertIsNone(estimate_openai_request_cost_usd("gpt-daybreak-red-latest", usage))

    def test_uses_fast_mode_prices_for_fast_and_priority_service_tiers(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 100_000,
            "completion_tokens": 10_000,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "service_tier": "fast",
        }

        self.assertAlmostEqual(3.0, estimate_openai_request_cost_usd("gpt-6-astra", usage) or 0)
        self.assertAlmostEqual(0.6, estimate_openai_request_cost_usd("gpt-6.1-sol", usage) or 0)
        self.assertAlmostEqual(0.3, estimate_openai_request_cost_usd("gpt-6.1-terra", usage) or 0)
        self.assertAlmostEqual(0.6, estimate_openai_request_cost_usd("gpt-6-sol", usage) or 0)
        self.assertAlmostEqual(0.03, estimate_openai_request_cost_usd("gpt-6-luna", usage) or 0)
        self.assertAlmostEqual(1.6, estimate_openai_request_cost_usd("gpt-5.6-sol", usage) or 0)
        self.assertAlmostEqual(0.64, estimate_openai_request_cost_usd("gpt-5.6-terra", usage) or 0)
        self.assertAlmostEqual(0.064, estimate_openai_request_cost_usd("gpt-5.6-luna", usage) or 0)
        self.assertAlmostEqual(0.63, estimate_openai_request_cost_usd("gpt-5.3-codex", usage) or 0)
        self.assertAlmostEqual(2.0, estimate_openai_request_cost_usd("gpt-5.5", usage) or 0)
        self.assertAlmostEqual(
            0.8,
            estimate_openai_request_cost_usd("gpt-5.4", {**usage, "service_tier": "priority"}) or 0,
        )
        self.assertIsNone(estimate_openai_request_cost_usd("gpt-5.5-pro", usage))
        self.assertIsNone(
            estimate_openai_request_cost_usd(
                "gpt-5.4",
                {**usage, "prompt_tokens": 300_000},
            )
        )

    def test_uses_cache_and_long_context_prices(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 300_000,
            "completion_tokens": 10_000,
            "cache_read_input_tokens": 100_000,
            "cache_creation_input_tokens": 20_000,
        }

        cost = estimate_openai_request_cost_usd("gpt-6-astra-2026-09-14", usage)

        self.assertAlmostEqual(5.05, cost or 0)

    def test_gpt_cache_prices_at_long_context_boundary(self) -> None:
        usage = {
            "usage_status": "known",
            "completion_tokens": 10_000,
            "cache_read_input_tokens": 100_000,
            "cache_creation_input_tokens": 20_000,
        }

        for service_tier, multiplier in (("standard", 1), ("fast", 2), ("priority", 2)):
            for model_name, prompt_tokens, standard_cost in (
                ("gpt-6.3-astra", 272_000, 1.856),
                ("gpt-6.3-astra", 272_001, 3.512016),
                ("gpt-6.2-astra", 272_000, 1.856),
                ("gpt-6.2-astra", 272_001, 3.512016),
                ("gpt-6.2-sol", 272_000, 0.464),
                ("gpt-6.2-sol", 272_001, 0.878004),
                ("gpt-6.1-sol", 272_000, 0.464),
                ("gpt-6.1-sol", 272_001, 0.878004),
                ("gpt-6.1-terra", 272_000, 0.232),
                ("gpt-6.1-terra", 272_001, 0.439002),
            ):
                with self.subTest(model_name=model_name, service_tier=service_tier, prompt_tokens=prompt_tokens):
                    cost = estimate_openai_request_cost_usd(
                        model_name,
                        {**usage, "service_tier": service_tier, "prompt_tokens": prompt_tokens},
                    )
                    self.assertIsNotNone(cost)
                    self.assertAlmostEqual(standard_cost * multiplier, cost)

    def test_unknown_model_or_incomplete_usage_is_not_zero_cost(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
        }

        self.assertIsNone(estimate_openai_request_cost_usd("unknown-model", usage))
        self.assertIsNone(estimate_openai_request_cost_usd("gpt-image-2", usage))
        self.assertIsNone(estimate_openai_request_cost_usd("gpt-image-1.5", usage))
        self.assertIsNone(
            estimate_openai_request_cost_usd(
                "gpt-6-astra",
                {**usage, "usage_status": "partial"},
            )
        )

    def test_rejects_cache_tokens_larger_than_prompt_tokens(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "cache_read_input_tokens": 8,
            "cache_creation_input_tokens": 3,
        }

        self.assertIsNone(estimate_openai_request_cost_usd("gpt-6-astra", usage))

    def test_estimates_image_models_from_text_and_image_token_details(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 150_000,
            "completion_tokens": 10_000,
            "input_tokens_details": {"text_tokens": 100_000, "image_tokens": 50_000},
            "output_tokens_details": {"text_tokens": 0, "image_tokens": 10_000},
        }

        self.assertAlmostEqual(1.2, estimate_openai_request_cost_usd("gpt-image-2.5-sunburst", usage) or 0)
        self.assertAlmostEqual(1.2, estimate_openai_request_cost_usd("gpt-image-2.6-sunburst", usage))
        self.assertAlmostEqual(1.2, estimate_openai_request_cost_usd("gpt-image-2.6-flare", usage))
        self.assertAlmostEqual(1.2, estimate_openai_request_cost_usd("gpt-image-2.5-flare", usage) or 0)
        self.assertAlmostEqual(
            1.2,
            estimate_openai_request_cost_usd("gpt-image-2-2026-09-23", usage) or 0,
        )

    def test_image_model_requires_complete_modality_details(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "input_tokens_details": {"text_tokens": 10, "image_tokens": 0},
        }

        self.assertIsNone(estimate_openai_request_cost_usd("gpt-image-2.5-sunburst", usage))
        self.assertIsNone(
            estimate_openai_request_cost_usd(
                "gpt-image-2.5-sunburst",
                {
                    **usage,
                    "output_tokens_details": {"text_tokens": 0, "image_tokens": 4},
                },
            )
        )

    def test_image_model_uses_cached_rate_for_single_modality_input(self) -> None:
        usage = {
            "usage_status": "known",
            "prompt_tokens": 100_000,
            "completion_tokens": 0,
            "input_tokens_details": {
                "text_tokens": 100_000,
                "image_tokens": 0,
                "cached_tokens": 25_000,
            },
            "output_tokens_details": {"text_tokens": 0, "image_tokens": 0},
        }

        self.assertAlmostEqual(0.40625, estimate_openai_request_cost_usd("gpt-image-2.5-sunburst", usage) or 0)

        mixed_input = {
            **usage,
            "input_tokens_details": {
                "text_tokens": 50_000,
                "image_tokens": 50_000,
                "cached_tokens": 25_000,
            },
        }
        self.assertIsNone(estimate_openai_request_cost_usd("gpt-image-2.5-sunburst", mixed_input))


if __name__ == "__main__":
    unittest.main()
