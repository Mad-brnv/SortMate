import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from config import SettingsStore, StateStore
from organizer import FileOrganizer


class OrganizerTests(unittest.TestCase):
    def _stores(self, base, root):
        settings = SettingsStore(base / "settings.json")
        settings.data.update({
            "root_folder": str(root),
            "system_prompt": "Use existing folders. Never delete permanently.",
            "api_profiles": [
                {"enabled": True, "name": "test", "protocol": "OpenAI-compatible", "base_url": "https://test/v1", "model": "test-model", "thinking": "default"},
                {"enabled": False, "name": "2", "protocol": "OpenAI-compatible", "base_url": "", "model": "", "thinking": "default"},
                {"enabled": False, "name": "3", "protocol": "OpenAI-compatible", "base_url": "", "model": "", "thinking": "default"},
                {"enabled": False, "name": "4", "protocol": "OpenAI-compatible", "base_url": "", "model": "", "thinking": "default"},
                {"enabled": False, "name": "5", "protocol": "OpenAI-compatible", "base_url": "", "model": "", "thinking": "default"},
            ],
            "allow_ai_file_trash": True,
            "allow_ai_empty_folder_trash": True,
            "allow_new_top_level_folders": False,
            "sort_exclude_folders": ".obsidian\n.trash\n.stfolder\n.git\n.sortmate_trash\nnode_modules",
            "sort_exclude_extensions": ".tmp",
            "sort_include_folders": "",
            "max_file_mb": 2,
            "batch_size": 8,
        })
        return settings, StateStore(base / "state.json")

    def test_protected_obsidian_and_trash_are_not_sent_to_ai(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / "vault"; root.mkdir()
            (root / "НРИ").mkdir()
            (root / ".obsidian").mkdir(); (root / ".obsidian" / "app.json").write_text("{}")
            (root / ".trash").mkdir(); (root / ".trash" / "old.md").write_text("old")
            (root / "inbox").mkdir(); (root / "inbox" / "a.md").write_text("hello")
            (root / "inbox" / "skip.tmp").write_text("skip")
            settings, state = self._stores(base, root)
            response = {"actions": [{"path": "inbox/a.md", "action": "move", "new_path": "НРИ/a.md", "reason": "existing category"}], "folder_actions": [], "summary": "Use НРИ"}
            with patch("organizer.get_profile_key", return_value="fake"), patch("organizer.request_plan", return_value=response) as ai:
                result = FileOrganizer(settings, state, lambda _: None).scan_and_organize()
            payload = ai.call_args.args[0]
            paths = {x["path"] for x in payload}
            self.assertEqual(paths, {"inbox/a.md"})
            self.assertTrue((root / "НРИ" / "a.md").exists())
            self.assertTrue((root / ".obsidian" / "app.json").exists())
            self.assertTrue((root / ".trash" / "old.md").exists())
            self.assertTrue((root / "inbox" / "skip.tmp").exists())  # excluded file stays on disk
            self.assertEqual(result["moved"], 1)

    def test_ai_delete_action_is_moved_to_sortmate_trash_not_deleted(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / "vault"; root.mkdir()
            (root / "inbox").mkdir(); f = root / "inbox" / "remove.md"; f.write_text("keep me")
            settings, state = self._stores(base, root)
            response = {"actions": [{"path": "inbox/remove.md", "action": "delete", "reason": "outdated"}], "folder_actions": []}
            with patch("organizer.get_profile_key", return_value="fake"), patch("organizer.request_plan", return_value=response):
                FileOrganizer(settings, state, lambda _: None).scan_and_organize()
            target = root / ".trash" / "SortMate" / "Files" / "inbox" / "remove.md"
            self.assertFalse(f.exists())
            self.assertEqual(target.read_text(), "keep me")

    def test_new_top_level_category_is_blocked_by_default(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / "vault"; root.mkdir()
            (root / "НРИ").mkdir(); (root / "inbox").mkdir()
            f = root / "inbox" / "a.md"; f.write_text("game notes")
            settings, state = self._stores(base, root)
            response = {"actions": [{"path": "inbox/a.md", "action": "move", "new_path": "ttrpg/a.md", "reason": "guess"}], "folder_actions": []}
            logs = []
            with patch("organizer.get_profile_key", return_value="fake"), patch("organizer.request_plan", return_value=response):
                FileOrganizer(settings, state, logs.append).scan_and_organize()
            self.assertTrue(f.exists())
            self.assertTrue(any("Новая корневая папка" in line for line in logs))

    def test_empty_folder_can_only_be_moved_to_trash_if_still_empty(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / "vault"; root.mkdir()
            (root / "inbox").mkdir(); (root / "inbox" / "a.md").write_text("text")
            (root / "empty-folder").mkdir()
            settings, state = self._stores(base, root)
            response = {"actions": [{"path": "inbox/a.md", "action": "keep"}], "folder_actions": [
                {"path": "empty-folder", "action": "trash_if_empty", "reason": "empty and obsolete"}
            ]}
            with patch("organizer.get_profile_key", return_value="fake"), patch("organizer.request_plan", return_value=response):
                result = FileOrganizer(settings, state, lambda _: None).scan_and_organize()
            dest = root / ".trash" / "SortMate" / "Folders" / "empty-folder"
            self.assertFalse((root / "empty-folder").exists())
            self.assertTrue(dest.is_dir())
            self.assertEqual(result["folders_trashed"], 1)

    def test_protected_folder_cannot_be_selected_as_root(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / ".obsidian"; root.mkdir()
            settings, state = self._stores(base, root)
            with self.assertRaisesRegex(RuntimeError, "защищённую папку"):
                FileOrganizer(settings, state, lambda _: None).scan_and_organize()

    def test_incremental_and_force_full_modes(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp); root = base / "vault"; root.mkdir()
            a = root / "a.md"; a.write_text("A")
            b = root / "b.md"; b.write_text("B")
            settings, state = self._stores(base, root)
            def keep_all(payload, folders, prompt, profiles, keys, log, stop):
                return {"actions": [{"path": x["path"], "action": "keep"} for x in payload], "folder_actions": []}
            with patch("organizer.get_profile_key", return_value="fake"), patch("organizer.request_plan", side_effect=keep_all) as ai:
                FileOrganizer(settings, state, lambda _: None).scan_and_organize()
                self.assertEqual(sum(len(c.args[0]) for c in ai.call_args_list), 2)
                ai.reset_mock()
                a.write_text("A changed")
                result = FileOrganizer(settings, state, lambda _: None).scan_and_organize()
                self.assertEqual(result["changed"], 1)
                self.assertEqual(sum(len(c.args[0]) for c in ai.call_args_list), 1)
                ai.reset_mock()
                result = FileOrganizer(settings, state, lambda _: None).scan_and_organize(force_full=True)
                self.assertEqual(result["changed"], 2)
                self.assertEqual(sum(len(c.args[0]) for c in ai.call_args_list), 2)


if __name__ == "__main__":
    unittest.main()
