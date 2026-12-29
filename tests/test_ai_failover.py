import unittest
from unittest.mock import patch

from ai_client import request_plan
from gemini_client_types import TaskCancelled


def profiles():
    return [
        {"enabled": True, "name": f"profile-{i}", "protocol": "OpenAI-compatible", "base_url": "https://example.test/v1", "model": f"model-{i}", "thinking": "default"}
        for i in range(1, 6)
    ]


class AIFailoverTests(unittest.TestCase):
    def test_falls_through_profiles_immediately_then_returns_success(self):
        tried = []
        def fake_call(profile, key, prompt, payload):
            tried.append(profile["name"])
            if profile["name"] in {"profile-1", "profile-2"}:
                raise RuntimeError("temporary failure")
            return '{"actions":[{"path":"a.md","action":"keep"}],"folder_actions":[],"summary":"done"}'
        with patch("ai_client._request_profile", side_effect=fake_call):
            result = request_plan(
                [{"path": "a.md"}], [], "prompt", profiles(), ["k1", "k2", "k3", "k4", "k5"], log=lambda _: None
            )
        self.assertEqual(tried, ["profile-1", "profile-2", "profile-3"])
        self.assertEqual(result["summary"], "done")

    def test_after_all_profiles_fail_waits_15_seconds_then_can_cancel(self):
        tried = []
        def fail(profile, key, prompt, payload):
            tried.append(profile["name"])
            raise RuntimeError("rate limited")
        with patch("ai_client._request_profile", side_effect=fail), \
             patch("ai_client._wait_cycle", side_effect=TaskCancelled("stop")) as wait:
            with self.assertRaises(TaskCancelled):
                request_plan(
                    [{"path": "a.md"}], [], "prompt", profiles(), ["k1", "k2", "k3", "k4", "k5"], log=lambda _: None
                )
        self.assertEqual(tried, [f"profile-{i}" for i in range(1, 6)])
        wait.assert_called_once()
        self.assertEqual(wait.call_args.args[2], 15)

    def test_disabled_or_empty_slots_keep_their_original_order(self):
        ps = profiles()
        ps[1]["enabled"] = False
        tried = []
        def fake_call(profile, key, prompt, payload):
            tried.append(profile["name"])
            return '{"actions":[{"path":"a.md","action":"keep"}]}'
        with patch("ai_client._request_profile", side_effect=fake_call):
            request_plan([{ "path": "a.md" }], [], "prompt", ps, ["k1", "k2", "", "k4", "k5"], log=lambda _: None)
        self.assertEqual(tried, ["profile-1"])

    def test_missing_keys_fail_fast_for_key_based_protocols(self):
        ps = profiles()
        ps[0]["protocol"] = "Gemini REST"
        for profile in ps[1:]:
            profile["enabled"] = False
        with self.assertRaisesRegex(RuntimeError, "Нет активного API-профиля"):
            request_plan([{"path": "a.md"}], [], "prompt", ps, ["", "", "", "", ""], log=lambda _: None)

    def test_openai_compatible_local_endpoint_can_work_without_key(self):
        with patch("ai_client._request_profile", return_value='{"actions":[{"path":"a.md","action":"keep"}]}'):
            result = request_plan([{"path": "a.md"}], [], "prompt", profiles(), ["", "", "", "", ""], log=lambda _: None)
        self.assertEqual(result["actions"][0]["action"], "keep")


if __name__ == "__main__":
    unittest.main()
