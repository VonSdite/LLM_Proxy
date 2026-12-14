import unittest

from src.services.proxy_response_builder import ProxyResponseBuilder
from src.translators.responses_bridge import (
    convert_openai_chat_response_to_responses,
    finalize_openai_responses_stream,
    translate_openai_chat_stream_payload_to_responses,
)


class ResponsesChatCompatibilityTests(unittest.TestCase):
    def test_stream_response_envelopes_include_output_and_error(self):
        chunks = translate_openai_chat_stream_payload_to_responses(
            "demo", {}, {}, {"error": {"message": "upstream error"}}, {}
        )
        self.assertEqual(
            [chunk.event for chunk in chunks], ["response.created", "response.in_progress", "response.failed"]
        )
        chunks.extend(
            ProxyResponseBuilder.build_stream_error_chunks(
                downstream_target_format="openai_responses",
                message="upstream error",
                error_type="transport_error",
                response_id="resp_demo",
                response_model="demo",
            )
        )
        for chunk in chunks:
            with self.subTest(event=chunk.event):
                response = chunk.payload["response"]
                self.assertEqual(response["output"], [])
                self.assertIs(response["background"], False)
                if chunk.event == "response.failed":
                    self.assertEqual(response["error"]["message"], "upstream error")
                else:
                    self.assertIsNone(response["error"])

    def test_usage_details_match_for_json_and_stream(self):
        for details, expected_input, reasoning in [
            ({}, {"cached_tokens": 0}, 0),
            (
                {"prompt_tokens_details": {"cache_creation_input_tokens": 2}},
                {"cached_tokens": 0, "cache_write_tokens": 2},
                0,
            ),
            (
                {"input_tokens_details": {"cached_tokens": 3}, "output_tokens_details": {"reasoning_tokens": 1}},
                {"cached_tokens": 3},
                1,
            ),
            (
                {"prompt_tokens_details": {"cached_tokens": 4}, "completion_tokens_details": {"reasoning_tokens": 2}},
                {"cached_tokens": 4},
                2,
            ),
        ]:
            with self.subTest(details=details):
                payload = {"choices": [], "usage": {"prompt_tokens": 8, "completion_tokens": 3, **details}}
                result = convert_openai_chat_response_to_responses("demo", {}, {}, payload)
                state = {}
                translate_openai_chat_stream_payload_to_responses("demo", {}, {}, payload, state)
                completed = finalize_openai_responses_stream("demo", {}, {}, state)[-1].payload["response"]
                for response in [result, completed]:
                    self.assertEqual(
                        response["usage"],
                        {
                            "input_tokens": 8,
                            "output_tokens": 3,
                            "total_tokens": 11,
                            "input_tokens_details": expected_input,
                            "output_tokens_details": {"reasoning_tokens": reasoning},
                        },
                    )
