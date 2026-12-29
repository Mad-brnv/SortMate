import json
import tempfile
import unittest
from pathlib import Path

from config import DEFAULT_MODEL, SettingsStore


class ConfigMigrationTests(unittest.TestCase):
    def test_v1_single_model_is_migrated_to_first_api_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            path.write_text(json.dumps({
                "root_folder": "C:/Vault",
                "model": "custom-old-model",
                "github_owner": "example",
            }), encoding="utf-8")
            settings = SettingsStore(path)
            self.assertEqual(settings.data["api_profiles"][0]["model"], "custom-old-model")
            self.assertEqual(settings.data["root_folder"], "C:/Vault")
            self.assertTrue(settings.data["sort_exclude_folders"].find(".obsidian") >= 0)

    def test_new_default_has_one_enabled_gemini_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = SettingsStore(Path(tmp) / "missing.json")
            self.assertTrue(settings.data["api_profiles"][0]["enabled"])
            self.assertEqual(settings.data["api_profiles"][0]["model"], DEFAULT_MODEL)
            self.assertFalse(settings.data["api_profiles"][1]["enabled"])


if __name__ == "__main__":
    unittest.main()
