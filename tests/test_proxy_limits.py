"""推理准入、增量事件解码和统计分帧的回归测试。"""

import json
import os
import random
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock

from src.application.proxy_gate import ProxyGate
from src.external.stream_probe import probe_stream_response
from src.proxy_core import decode_stream_events
from src.proxy_core.limits import ProxyLimits, ProxyRequestState, current_proxy_request
from src.proxy_core.stream_frames import StreamEventTooLarge, StreamFrames
from src.services.upstream_observation import ObservedResponse, iter_upstream_events


class StreamFrameTests(unittest.TestCase):
    def test_mixed_sse_separators_across_every_split(self):
        raw = ': ignored\r\n\r\nevent: delta\r\ndata: {"text":\r\ndata: "你好"}\r\n\ndata: {"seq":2}\n\r\ndata: [DONE]\r\n\r\n'.encode()
        for boundary in range(len(raw) + 1):
            with self.subTest(boundary=boundary):
                chunks = [raw[:boundary], b"", raw[boundary:]]
                events = list(decode_stream_events(chunks, "sse_json"))
                self.assertEqual([{"text": "你好"}, {"seq": 2}, "[DONE]"], [e.payload for e in events])
                self.assertEqual("delta", events[0].event)

    def test_byte_at_a_time_ndjson_and_tail(self):
        raw = '{"answer":"测试"}\r\n\n{"value":1}'.encode()
        events = decode_stream_events([bytes([byte]) for byte in raw], "ndjson")
        self.assertEqual([{"answer": "测试"}, {"value": 1}], [e.payload for e in events])

    def test_limit_applies_per_event_and_excludes_split_delimiters(self):
        for ndjson, separator in [(True, b"\r\n"), (False, b"\r\n\r\n"), (False, b"\n\r\n")]:
            stream = StreamFrames(ndjson=ndjson, max_bytes=5)
            data = (b"abcde" + separator) * 100
            parts = [data[:6], data[6:7], data[7:8], data[8:]]
            self.assertEqual(["abcde"] * 100, [v for chunk in parts for v in stream.feed(chunk)])
            self.assertEqual("", stream.finish())
            with self.assertRaises(StreamEventTooLarge):
                list(stream.feed(b"abcdef" + separator))

    def test_large_event_with_and_without_delimiter(self):
        token = current_proxy_request.set(ProxyRequestState(ProxyLimits(max_stream_event_bytes=64)))
        self.addCleanup(current_proxy_request.reset, token)
        for fmt in ("ndjson", "sse_text", "sse_json"):
            for segments in ([b"test" * 32000], [b"a" * 60, b"a" * 5], [b"a" * 10] * 8):
                with self.subTest(fmt=fmt, length=sum(map(len, segments))):
                    with self.assertRaises(StreamEventTooLarge):
                        list(decode_stream_events(segments, fmt))

    def test_reject_excess_before_waiting_for_another_chunk(self):
        for ndjson in (True, False):
            frames = StreamFrames(ndjson=ndjson, max_bytes=4)
            with self.assertRaises(StreamEventTooLarge):
                list(frames.feed(b"12345"))

    def test_split_sse_header_probe_keeps_iterator_and_does_not_wait_for_eof(self):
        class Response:
            status_code = 200
            headers = {"Content-Type": "application/json"}

            def iter_content(self, chunk_size=None):
                yield b"\nd"
                yield b"ata"
                yield b": "
                yield b"[DONE]\n\n"
                raise AssertionError("Read after terminal event")

        prefetched, is_stream = probe_stream_response(Response())
        self.assertTrue(is_stream)
        self.assertEqual(["done"], [e.kind for e in iter_upstream_events(prefetched, "sse_json")])

    def test_large_terminal_event_is_observed_and_traced_once(self):
        data = (
            b'event: response.completed\ndata: {"response":{"model":"upstream","output":"' + b"x" * 1100000 + b'"}}\n\n'
        )

        class Response:
            status_code = 200

            def iter_content(self, chunk_size):
                for offset in range(0, len(data), chunk_size):
                    yield data[offset : offset + chunk_size]
                raise AssertionError("Read after terminal event")

        attempts = []
        trace = bytearray()
        observed = ObservedResponse(Response(), attempts.append, "demo", stream=True)
        events = list(iter_upstream_events(observed, "sse_json", trace.extend))
        self.assertEqual(1, len(events))
        self.assertEqual(data, trace)
        self.assertEqual(["success"], [item["outcome"] for item in attempts])
        self.assertEqual("upstream", attempts[0]["response_model"])

    def test_observer_discards_oversized_event_until_boundary_and_recovers(self):
        for ndjson, separator in [(True, b"\n"), (False, b"\n\n")]:
            stream = StreamFrames(ndjson=ndjson, max_bytes=16, observe=True)
            self.assertEqual([], list(stream.feed(b"x" * 1024)))
            self.assertEqual(["next"], list(stream.feed(b"tail" + separator + b"next" + separator)))
            self.assertTrue(stream.skipped)

    def test_long_random_partitions_keep_multiple_frames(self):
        rng = random.Random(73)
        data = b"".join(
            b"data: " + json.dumps({"i": i}).encode() + rng.choice([b"\n\n", b"\r\n\r\n", b"\r\n\n"])
            for i in range(6000)
        )
        parts = [data[:83000]]
        pos = len(parts[0])
        while pos < len(data):
            size = rng.randint(1, 100)
            parts.append(data[pos : pos + size])
            pos += size
        self.assertEqual(list(range(6000)), [e.payload["i"] for e in decode_stream_events(parts, "sse_json")])

    def test_completion_stops_reading_before_http_eof_but_keeps_usage(self):
        def chunks(last):
            yield b'data: {"choices":[{"finish_reason":"stop"}]}\n\n'
            yield b'data: {"usage":{"total_tokens":3}}\n\n'
            yield last
            self.fail("Read after terminal event")

        for tail in (
            b"data: [DONE]\n\n",
            b'data: {"type":"message_stop"}\n\n',
            b'data: {"type":"response.completed"}\n\n',
        ):
            events = list(decode_stream_events(chunks(tail), "sse_json"))
            self.assertEqual(3, len(events))
            self.assertEqual(3, events[1].payload["usage"]["total_tokens"])

    def test_nonblocking_http_stream_without_transfer_encoding(self):
        import io

        import requests
        from urllib3.response import HTTPResponse

        response = requests.Response()
        response.status_code = 200
        response.raw = HTTPResponse(body=io.BytesIO(b"data: [DONE]\n\n"), preload_content=False)
        attempts = []
        observed = ObservedResponse(response, attempts.append, "demo", stream=True)
        self.addCleanup(observed.close)
        self.assertEqual(
            ["done"], [e.kind for e in decode_stream_events(observed.iter_content(chunk_size=None), "sse_json")]
        )
        self.assertEqual(["success"], [attempt["outcome"] for attempt in attempts])


class ProxyLimitsTests(unittest.TestCase):
    def test_positive_integer_settings(self):
        self.assertEqual(128, ProxyLimits.from_mapping({}).max_concurrency)
        self.assertEqual(4, ProxyLimits.from_mapping({"max_concurrency": 4}).max_concurrency)
        for field in (
            "max_concurrency",
            "first_response_timeout_seconds",
            "total_timeout_seconds",
            "max_stream_event_bytes",
        ):
            for value in (None, 0, -1, False, True, "5", 1.5):
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, field):
                    ProxyLimits.from_mapping({field: value})

    def test_rejected_burst_is_counted_without_another_rejection(self):
        logger = Mock()
        gate = ProxyGate(ProxyLimits(max_concurrency=1), logger)
        with gate.admit(None) as active:
            self.assertIsNotNone(active)
            for _ in range(17):
                with gate.admit(None) as rejected:
                    self.assertIsNone(rejected)
        self.assertEqual(0, gate.active)
        self.assertIsNone(current_proxy_request.get())
        gate.report_rejections()
        gate.report_rejections()
        logger.warning.assert_called_once_with("Proxy capacity reached: limit=%d rejected=%d", 1, 17)

    def test_gevent_limits_in_real_listener(self):
        self._run_scenario("proxy_limits_scenario.py", "Proxy pressure checks passed")

    def test_mixed_oauth_mapping_and_privacy_pressure(self):
        self._run_scenario("proxy_routing_pressure_scenario.py", "Mixed route pressure checks passed")

    def _run_scenario(self, filename, success_marker):
        script = Path(__file__).with_name(filename)
        root = script.parents[1]
        tmp = root / "tmp"
        tmp.mkdir(exist_ok=True)
        env = {**os.environ, "TMP": str(tmp), "TEMP": str(tmp), "TMPDIR": str(tmp), "PYTHONUTF8": "1"}
        result = subprocess.run(
            [sys.executable, str(script)],
            cwd=root,
            capture_output=True,
            encoding="utf-8",
            timeout=35,
            env=env,
            check=False,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn(success_marker, result.stdout)
