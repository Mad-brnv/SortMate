import tempfile
import unittest
from pathlib import Path

from path_safety import is_excluded, is_included, normalize_relative_path
from config import HARD_EXCLUDED_DIRS


class FilterTests(unittest.TestCase):
    def test_hard_protected_directories_are_always_excluded(self):
        for path in [".obsidian/app.json", ".trash/old.md", ".stfolder/marker", ".git/config", ".sortmate_trash/old"]:
            with self.subTest(path=path):
                self.assertTrue(is_excluded(path, [], set()))

    def test_custom_folder_globs_match_any_level(self):
        self.assertTrue(is_excluded("work/backup-old/report.md", ["*backup*"], set()))
        self.assertTrue(is_excluded("project/.env.local", [".env*"], set()))
        self.assertFalse(is_excluded("work/notes/report.md", ["*backup*"], set()))

    def test_extensions_and_include_filters(self):
        self.assertTrue(is_excluded("bin/program.EXE", [], {".exe"}))
        self.assertTrue(is_included("НРИ/Монстры/Лич.md", ["НРИ"]))
        self.assertFalse(is_included("Личное/Заметка.md", ["НРИ"]))
        self.assertTrue(is_included("anything.md", []))

    def test_paths_cannot_escape_or_target_protected_dirs(self):
        for value in ["../outside.md", "/tmp/out.md", r"C:\\Windows\\win.ini", ".trash/file.md", ".obsidian/app.json"]:
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    normalize_relative_path(value)
        self.assertEqual(normalize_relative_path("НРИ/Монстры/Лич.md").as_posix(), "НРИ/Монстры/Лич.md")


if __name__ == "__main__":
    unittest.main()
