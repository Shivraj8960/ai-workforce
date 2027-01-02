import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import math
import threading
import unittest
from unittest.mock import patch

from PIL import Image

import local_agent_client
import local_agent_protocol
import phase4_agent
import vision_engine
from vision_engine import (
    MAX_SCREENSHOT_BYTES,
    AnthropicVisionProvider,
    MockVisionProvider,
    VisionEngine,
    create_vision_provider,
    fit_for_claude,
)


def screenshot_bytes(width=64, height=48, image_format="PNG"):
    image = Image.new("RGB", (width, height), color=(20, 40, 60))
    output = io.BytesIO()
    image.save(output, format=image_format)
    image.close()
    return output.getvalue()


class FixedVisionProvider:
    def __init__(self, elements):
        self.elements = elements
        self.image_bytes = None

    def analyze(self, image_bytes, _screen_width, _screen_height):
        self.image_bytes = image_bytes
        return self.elements


class VisionEngineTests(unittest.TestCase):
    def setUp(self):
        self.provider_env = patch.dict("os.environ", {"NEX_VISION_PROVIDER": "mock"})
        self.provider_env.start()

    def tearDown(self):
        self.provider_env.stop()

    def test_mock_provider_returns_structured_owner_neutral_observation(self):
        with patch.dict("os.environ", {"NEX_VISION_PROVIDER": "mock"}):
            observation = VisionEngine().analyze_screenshot(
                screenshot_bytes(), "device-a"
            )

        self.assertEqual(observation["device_id"], "device-a")
        self.assertEqual(observation["screen_dimensions"], {"width": 64, "height": 48})
        self.assertEqual(observation["elements"], [])
        self.assertTrue(observation["observation_id"])
        self.assertTrue(observation["timestamp"])
        self.assertIsInstance(MockVisionProvider(), MockVisionProvider)

    def test_elements_are_bounded_and_low_confidence_is_ambiguous(self):
        provider = FixedVisionProvider(
            [
                {
                    "type": "button",
                    "description": "Continue",
                    "x": 4,
                    "y": 5,
                    "width": 20,
                    "height": 10,
                    "confidence": 0.6,
                }
            ]
        )
        observation = VisionEngine(provider).analyze_screenshot(
            screenshot_bytes(), "device-a"
        )
        element = observation["elements"][0]
        self.assertEqual(element["element_id"], "element-1")
        self.assertEqual(element["bounding_box"]["x"], 4)
        self.assertTrue(element["ambiguous"])

    def test_invalid_images_and_out_of_bounds_boxes_are_rejected(self):
        engine = VisionEngine()
        with self.assertRaises(ValueError):
            engine.analyze_screenshot(b"not an image", "device-a")
        with self.assertRaises(ValueError):
            engine.analyze_screenshot(b"x" * (MAX_SCREENSHOT_BYTES + 1), "device-a")

        invalid_provider = FixedVisionProvider(
            [
                {
                    "type": "button",
                    "description": "Outside image",
                    "x": 60,
                    "y": 0,
                    "width": 10,
                    "height": 10,
                    "confidence": 0.99,
                }
            ]
        )
        with self.assertRaisesRegex(ValueError, "out-of-bounds"):
            VisionEngine(invalid_provider).analyze_screenshot(
                screenshot_bytes(), "device-a"
            )

    def test_oversized_dimensions_and_unknown_provider_fail_closed(self):
        with patch.dict("os.environ", {"NEX_VISION_PROVIDER": "mock"}):
            with self.assertRaisesRegex(ValueError, "dimensions"):
                VisionEngine().analyze_screenshot(
                    screenshot_bytes(width=4097, height=1), "device-a"
                )
        with patch.dict("os.environ", {"NEX_VISION_PROVIDER": "unconfigured"}):
            with self.assertRaises(RuntimeError):
                VisionEngine().analyze_screenshot(screenshot_bytes(), "device-a")

    def test_remote_provider_requires_redaction_and_receives_redacted_pixels(self):
        provider = FixedVisionProvider([])
        with patch.dict("os.environ", {"NEX_VISION_PROVIDER": "openai"}):
            with self.assertRaisesRegex(ValueError, "redaction"):
                VisionEngine(provider).analyze_screenshot(
                    screenshot_bytes(), "device-a"
                )
            VisionEngine(provider).analyze_screenshot(
                screenshot_bytes(),
                "device-a",
                provider_name="openai",
                redaction_boxes=[
                    {"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}
                ],
            )
        with Image.open(io.BytesIO(provider.image_bytes)) as redacted:
            redacted.load()
            self.assertLess(sum(redacted.getpixel((32, 24))), 40)


class ElementLimitTests(unittest.TestCase):
    """Whatever a provider answers, the endpoint may only see a ValueError."""

    def analyze(self, **changes):
        element = {
            "type": "button", "description": "Save", "x": 1, "y": 1,
            "width": 5, "height": 5, "confidence": 0.9, **changes,
        }
        with patch.dict("os.environ", {"NEX_VISION_PROVIDER": "mock"}):
            return VisionEngine(FixedVisionProvider([element])).analyze_screenshot(
                screenshot_bytes(), "device-a"
            )

    def test_strange_values_are_refused_without_crashing(self):
        self.assertEqual(len(self.analyze()["elements"]), 1)
        for changes in (
            {"type": ["button"]}, {"type": None}, {"x": 10 ** 400}, {"x": -(10 ** 400)},
            {"x": math.nan}, {"width": math.inf}, {"confidence": math.nan},
            {"confidence": 1.1}, {"y": "1"}, {"y": True}, {"width": 0},
        ):
            with self.subTest(changes=str(changes)[:40]), self.assertRaises(ValueError):
                self.analyze(**changes)


REDACTION = [{"x": 0, "y": 0, "width": 0.01, "height": 0.01}]
API_KEY = "test-vision-key-never-shown"


def box(x1, y1, x2, y2, **changes):
    return {
        "type": "button", "description": "Save", "x1": x1, "y1": y1, "x2": x2, "y2": y2,
        "confidence": 0.9, **changes,
    }


def claude_answer(elements, stop_reason="end_turn", text=None):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "test",
        "stop_reason": stop_reason, "stop_sequence": None,
        "usage": {"input_tokens": 11, "output_tokens": 7},
        "content": [
            {"type": "thinking", "thinking": "", "signature": "s"},
            {"type": "text", "text": json.dumps({"elements": elements}) if text is None else text},
        ],
    }


def openai_answer(content):
    return {
        "id": "1", "object": "chat.completion", "created": 1, "model": "test",
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18},
    }


@contextmanager
def provider_server(provider, answer, status=200, **settings):
    """The real SDK of the provider talks to a server on this machine."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((self.path, dict(self.headers), json.loads(body)))
            data = json.dumps(answer).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch.dict("os.environ", {
            "NEX_VISION_PROVIDER": provider, "NEX_VISION_API_KEY": API_KEY,
            "NEX_VISION_BASE_URL": f"http://127.0.0.1:{server.server_port}",
            "NO_PROXY": "127.0.0.1", **settings,
        }):
            yield requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def analyze(width=64, height=48, boxes=REDACTION):
    return VisionEngine().analyze_screenshot(
        screenshot_bytes(width, height), "device-a", redaction_boxes=boxes
    )


class AnthropicProviderTests(unittest.TestCase):
    def test_small_screen_is_sent_unchanged_and_positions_are_kept(self):
        with provider_server("anthropic", claude_answer([box(4, 5, 24, 15)])) as requests:
            observation = analyze()
        self.assertEqual(observation["provider"], "anthropic")
        self.assertEqual(
            observation["elements"][0]["bounding_box"],
            {"x": 4, "y": 5, "width": 20, "height": 10},
        )
        path, headers, body = requests[0]
        self.assertEqual(path, "/v1/messages")
        self.assertIn(API_KEY, " ".join(headers.values()))
        self.assertEqual(body["model"], "claude-opus-5-6")
        for refused in ("temperature", "top_p", "top_k", "tools", "tool_choice", "thinking"):
            self.assertNotIn(refused, body)
        image, text = body["messages"][0]["content"]
        # A screen that the service would scale down must fail, not shift positions.
        self.assertEqual(image["transformations"], {"oversized_image": "error"})
        self.assertEqual(image["source"]["media_type"], "image/jpeg")
        with Image.open(io.BytesIO(base64.b64decode(image["source"]["data"]))) as sent:
            self.assertEqual(sent.size, (64, 48))
        self.assertIn("64x48", text["text"])
        self.assertIn("untrusted", body["system"])
        schema = body["output_config"]["format"]["schema"]
        item = schema["properties"]["elements"]["items"]
        self.assertFalse(schema["additionalProperties"])
        self.assertFalse(item["additionalProperties"])
        self.assertEqual(set(item["required"]), set(item["properties"]))
        self.assertEqual(set(item["properties"]["type"]["enum"]), vision_engine.ELEMENT_TYPES)

    def test_big_screen_is_scaled_down_and_positions_are_scaled_back(self):
        width, height = 3840, 2160
        sent_width, sent_height = fit_for_claude(width, height)
        self.assertLess(sent_width, width)
        half = box(sent_width / 2, sent_height / 2, sent_width, sent_height)
        with provider_server("anthropic", claude_answer([half])) as requests:
            observation = analyze(width, height)
        source = requests[0][2]["messages"][0]["content"][0]["source"]
        with Image.open(io.BytesIO(base64.b64decode(source["data"]))) as sent:
            self.assertEqual(sent.size, (sent_width, sent_height))
        self.assertEqual(observation["screen_dimensions"], {"width": width, "height": height})
        found = observation["elements"][0]["bounding_box"]
        self.assertEqual(found, {"x": 1920, "y": 1080, "width": 1920, "height": 1080})

    def test_sent_size_always_fits_the_documented_limits(self):
        # Example of the provider's documentation, with the limits of the smaller tier.
        self.assertEqual(fit_for_claude(1075, 1520, 1568, 1568), (924, 1307))
        for size in ((1, 1), (1920, 1080), (2560, 1440), (3840, 2160), (2160, 3840),
                     (4096, 2929), (4096, 1), (1, 4096), (3464, 3464)):
            width, height = fit_for_claude(*size)
            across, down = math.ceil(width / 28), math.ceil(height / 28)
            with self.subTest(size=size):
                self.assertLessEqual(max(across, down) * 28, 2576)
                self.assertLessEqual(across * down, 4784)
                self.assertLessEqual(width, size[0])
                self.assertLessEqual(height, size[1])
        self.assertEqual(fit_for_claude(1920, 1080), (1920, 1080))

    def test_box_may_touch_the_invisible_padding_but_not_leave_it(self):
        # 64x48 is padded to 84x56 by the service.
        with provider_server("anthropic", claude_answer([box(50, 40, 84, 56)])):
            found = analyze()["elements"][0]["bounding_box"]
        self.assertEqual(found, {"x": 50, "y": 40, "width": 14, "height": 8})
        for outside in (box(50, 40, 85, 56), box(50, 40, 84, 57), box(-1, 0, 5, 5),
                        box(70, 10, 80, 20), box(20, 20, 10, 30), box(5.5, 5, 5.5, 9)):
            with self.subTest(outside=outside), provider_server(
                "anthropic", claude_answer([outside])
            ), self.assertRaises(ValueError):
                analyze()

    def test_incomplete_refused_or_malformed_answers_store_nothing(self):
        good = [box(4, 5, 24, 15)]
        answers = [claude_answer(good, stop_reason=reason) for reason in (
            "refusal", "max_tokens", "schema_enforcement_failed", "tool_use", "pause_turn",
            "model_context_window_exceeded", None,
        )]
        answers += [claude_answer([], text=text) for text in (
            "", "not json", "[]", "{}", '{"elements": null}', '{"elements": [1]}',
            '{"elements": [{}]}',
        )]
        answers += [
            {**claude_answer([]), "content": []},
            claude_answer(good * 101),
            claude_answer([box(4, 5, 24, 15, type="password")]),
            claude_answer([box(4, 5, 10 ** 400, 15)]),
            claude_answer([box("4", 5, 24, 15)]),
            claude_answer([box(True, 5, 24, 15)]),
        ]
        for answer in answers:
            with self.subTest(answer=str(answer)[:150]), provider_server("anthropic", answer):
                with self.assertRaises((ValueError, RuntimeError)):
                    analyze()

    def test_configuration_mistakes_fail_before_anything_is_sent(self):
        with provider_server("anthropic", claude_answer([])) as requests:
            with self.assertRaisesRegex(ValueError, "redaction"):
                analyze(boxes=None)
            for name in ("NEX_VISION_API_KEY", "NEX_VISION_MODEL"):
                with self.subTest(name=name), patch.dict("os.environ", {name: " "}):
                    with self.assertRaisesRegex(RuntimeError, name):
                        analyze()
            with self.assertRaisesRegex(RuntimeError, "does not match"):
                create_vision_provider("openai")
        self.assertEqual(requests, [])

    def test_only_the_configured_key_and_address_are_used(self):
        with patch.dict("os.environ", {
            "NEX_VISION_PROVIDER": "anthropic", "NEX_VISION_API_KEY": API_KEY,
            "NEX_VISION_BASE_URL": "", "ANTHROPIC_BASE_URL": "https://other.example",
            "ANTHROPIC_API_KEY": "other-key", "ANTHROPIC_AUTH_TOKEN": "other-token",
        }):
            client = AnthropicVisionProvider().client
        self.assertEqual(client.base_url.host, "api.anthropic.com")
        self.assertEqual(client.api_key, API_KEY)
        self.assertIsNone(client.auth_token)
        self.assertEqual(client.max_retries, 0)

    def test_redacted_pixels_are_black_in_what_is_sent(self):
        covered = [{"x": 0.25, "y": 0.25, "width": 0.5, "height": 0.5}]
        for size in ((64, 48), (3840, 2160)):
            with self.subTest(size=size), provider_server(
                "anthropic", claude_answer([])
            ) as requests:
                analyze(*size, boxes=covered)
            source = requests[0][2]["messages"][0]["content"][0]["source"]
            with Image.open(io.BytesIO(base64.b64decode(source["data"]))) as sent:
                self.assertLess(
                    sum(sent.getpixel((sent.width // 2, sent.height // 2))), 40
                )


class RemoteProviderErrorTests(unittest.TestCase):
    def test_openai_requests_have_the_form_that_the_model_accepts(self):
        for model, expected in (
            ("", {"max_completion_tokens": 8000, "reasoning_effort": "low"}),
            ("gpt-4o-2024-11-20", {"max_tokens": 3000, "temperature": 0}),
        ):
            settings = {"NEX_VISION_MODEL": model} if model else {}
            with self.subTest(model=model), provider_server(
                "openai", openai_answer('{"elements":[]}'), **settings
            ) as requests:
                analyze()
            sent = requests[0][2]
            names = ("max_tokens", "max_completion_tokens", "temperature", "reasoning_effort")
            self.assertEqual({key: sent[key] for key in names if key in sent}, expected)

    def test_the_tokens_of_a_call_are_known_afterwards(self):
        screen = screenshot_bytes()
        for name, answer in (("openai", openai_answer('{"elements":[]}')), ("anthropic", claude_answer([]))):
            with self.subTest(provider=name), provider_server(name, answer):
                provider = create_vision_provider(name)
                self.assertIsNone(provider.used)
                provider.analyze(screen, 64, 48)
                self.assertEqual((provider.used, provider.refused), ((11, 7), False))
            with self.subTest(provider=name, status=429), provider_server(name, {}, status=429):
                provider = create_vision_provider(name)
                with self.assertRaises(RuntimeError):
                    provider.analyze(screen, 64, 48)
                self.assertEqual((provider.used, provider.refused), (None, True))

    def test_service_errors_become_one_safe_error_without_a_retry(self):
        for provider in ("openai", "anthropic"):
            for status in (400, 401, 403, 404, 413, 429, 500, 529):
                answer = {"type": "error", "error": {"type": "x", "message": "secret detail"}}
                with self.subTest(provider=provider, status=status), provider_server(
                    provider, answer, status=status
                ) as requests, self.assertLogs("vision_engine", "WARNING") as logs:
                    with self.assertRaises(RuntimeError) as caught:
                        analyze()
                self.assertEqual(len(requests), 1)
                self.assertTrue(caught.exception.__suppress_context__)
                shown = str(caught.exception) + " ".join(logs.output)
                self.assertNotIn(API_KEY, shown)
                self.assertNotIn("secret detail", shown)
                self.assertIn(str(status), " ".join(logs.output))

    def test_unreachable_service_is_the_same_safe_error(self):
        for provider in ("openai", "anthropic"):
            with self.subTest(provider=provider), patch.dict("os.environ", {
                "NEX_VISION_PROVIDER": provider, "NEX_VISION_API_KEY": API_KEY,
                "NEX_VISION_BASE_URL": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1",
            }), self.assertLogs("vision_engine", "WARNING"):
                with self.assertRaisesRegex(RuntimeError, "request failed"):
                    analyze()

    def test_openai_answers(self):
        element = {"type": "button", "description": "Save", "x": 4, "y": 5,
                   "width": 20, "height": 10, "confidence": 0.9}
        with provider_server("openai", openai_answer(json.dumps({"elements": [element]}))):
            self.assertEqual(analyze()["elements"][0]["bounding_box"]["width"], 20)
        for answer in (openai_answer(None), openai_answer("x"), openai_answer("[]"),
                       {**openai_answer(""), "choices": []},
                       {**openai_answer(""), "choices": None}):
            with self.subTest(answer=answer), provider_server("openai", answer):
                with self.assertRaises((ValueError, RuntimeError)):
                    analyze()


class ProviderAgreementTests(unittest.TestCase):
    def test_local_agent_accepts_every_provider_only_with_redaction(self):
        def validate(payload):
            return local_agent_protocol.validate_command({
                "type": "command", "command_id": "c", "action": "capture_screen",
                "payload": payload, "execution_enabled": True,
            })

        validate({"vision_provider": "mock"})
        for provider in ("openai", "anthropic"):
            validate({"vision_provider": provider, "redaction_boxes": REDACTION})
            with self.subTest(provider=provider), self.assertRaisesRegex(ValueError, "redaction"):
                validate({"vision_provider": provider})
        with self.assertRaisesRegex(ValueError, "provider"):
            validate({"vision_provider": "other", "redaction_boxes": REDACTION})

    def test_each_wait_is_longer_than_the_one_inside_it(self):
        self.assertLess(
            vision_engine.PROVIDER_TIMEOUT_SECONDS,
            local_agent_client.OBSERVATION_UPLOAD_TIMEOUT_SECONDS,
        )
        self.assertLess(
            local_agent_client.OBSERVATION_UPLOAD_TIMEOUT_SECONDS,
            phase4_agent.AGENT_SCREEN_ANALYSIS_TIMEOUT_SECONDS,
        )
        # deploy/nginx/nex-ai.conf gives up after 75 seconds.
        self.assertLess(phase4_agent.AGENT_SCREEN_ANALYSIS_TIMEOUT_SECONDS, 75)


if __name__ == "__main__":
    unittest.main()
