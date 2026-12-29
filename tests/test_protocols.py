import unittest
from unittest.mock import patch

from ai_client import _request_profile


class FakeResponse:
    status_code = 200
    text = ""
    content = b"x"
    def __init__(self, body): self.body = body
    def json(self): return self.body


class ProtocolTests(unittest.TestCase):
    def test_openai_compatible_custom_host_and_reasoning(self):
        response = FakeResponse({"choices": [{"message": {"content": '{"actions":[],"folder_actions":[]}'} }]})
        with patch("ai_client.requests.post", return_value=response) as post:
            text = _request_profile({
                "protocol": "OpenAI-compatible", "base_url": "http://localhost:11434/v1",
                "model": "qwen2.5:14b", "thinking": "high",
            }, "", "system", {"files": []})
        args = post.call_args
        self.assertEqual(args.args[0], "http://localhost:11434/v1/chat/completions")
        self.assertNotIn("Authorization", args.kwargs["headers"])
        self.assertEqual(args.kwargs["json"]["reasoning_effort"], "high")
        self.assertIn('"files": []', args.kwargs["json"]["messages"][1]["content"])
        self.assertIn('"actions"', text)

    def test_gemini_rest_uses_header_key_model_and_thinking_level(self):
        response = FakeResponse({"candidates": [{"content": {"parts": [{"text": '{"actions":[],"folder_actions":[]}'}]}}]})
        with patch("ai_client.requests.post", return_value=response) as post:
            _request_profile({
                "protocol": "Gemini REST", "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "model": "gemini-custom-model", "thinking": "medium",
            }, "g-key", "system", {"files": []})
        self.assertEqual(post.call_args.args[0], "https://generativelanguage.googleapis.com/v1beta/models/gemini-custom-model:generateContent")
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "g-key")
        self.assertEqual(post.call_args.kwargs["json"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "MEDIUM")

    def test_anthropic_base_url_can_include_v1(self):
        response = FakeResponse({"content": [{"type": "text", "text": '{"actions":[]}'}]})
        with patch("ai_client.requests.post", return_value=response) as post:
            _request_profile({
                "protocol": "Anthropic Messages", "base_url": "https://gateway.example/v1",
                "model": "claude-custom", "thinking": "default",
            }, "a-key", "system", {"files": []})
        self.assertEqual(post.call_args.args[0], "https://gateway.example/v1/messages")

    def test_anthropic_messages_endpoint_and_thinking(self):
        response = FakeResponse({"content": [{"type": "thinking", "thinking": "..."}, {"type": "text", "text": '{"actions":[],"folder_actions":[]}'}]})
        with patch("ai_client.requests.post", return_value=response) as post:
            _request_profile({
                "protocol": "Anthropic Messages", "base_url": "https://api.anthropic.com",
                "model": "claude-custom", "thinking": "medium",
            }, "a-key", "system", {"files": []})
        body = post.call_args.kwargs["json"]
        self.assertEqual(post.call_args.args[0], "https://api.anthropic.com/v1/messages")
        self.assertEqual(post.call_args.kwargs["headers"]["x-api-key"], "a-key")
        self.assertEqual(body["thinking"]["type"], "enabled")
        self.assertEqual(body["thinking"]["budget_tokens"], 4096)


if __name__ == "__main__":
    unittest.main()
