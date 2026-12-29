from __future__ import annotations
import fnmatch
import os
import stat
from pathlib import Path, PureWindowsPath
from config import HARD_EXCLUDED_DIRS


def is_linklike(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    if os.name == "nt":
        try:
            attrs = path.stat(follow_symlinks=False).st_file_attributes
            return bool(attrs & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        except (OSError, AttributeError):
            return False
    return False


def lines(value: str) -> list[str]:
    return [line.strip().replace("\\", "/").strip("/") for line in str(value or "").splitlines() if line.strip()]


def is_hard_excluded(relative: str) -> bool:
    parts = Path(relative).parts
    return any(part.casefold() in {x.casefold() for x in HARD_EXCLUDED_DIRS} for part in parts)


def matches_folder_rule(relative: str, rules: list[str]) -> bool:
    path = relative.replace("\\", "/").strip("/")
    components = path.split("/") if path else []
    for pattern in rules:
        pattern = pattern.replace("\\", "/").strip("/")
        if fnmatch.fnmatch(path.casefold(), pattern.casefold()):
            return True
        if any(fnmatch.fnmatch(component.casefold(), pattern.casefold()) for component in components):
            return True
        if path.casefold() == pattern.casefold() or path.casefold().startswith(pattern.casefold().rstrip("/") + "/"):
            return True
    return False


def is_excluded(relative: str, folder_rules: list[str], extensions: set[str]) -> bool:
    if is_hard_excluded(relative):
        return True
    path = relative.replace("\\", "/")
    if matches_folder_rule(path, folder_rules):
        return True
    return Path(path).suffix.casefold() in {x.casefold() for x in extensions}


def is_included(relative: str, include_rules: list[str]) -> bool:
    if not include_rules:
        return True
    path = relative.replace("\\", "/").strip("/")
    return matches_folder_rule(path, include_rules)


def normalize_relative_path(value: str) -> Path:
    value = str(value or "").strip().replace("\\", "/")
    if not value or value.startswith("/") or PureWindowsPath(value).is_absolute() or PureWindowsPath(value).drive:
        raise ValueError("Путь должен быть относительным.")
    parts = [p for p in value.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts) or any("\x00" in p for p in parts):
        raise ValueError("Недопустимый путь.")
    if parts[0].casefold() in {x.casefold() for x in HARD_EXCLUDED_DIRS}:
        raise ValueError("Нельзя перемещать файлы в системные/защищённые папки.")
    return Path(*parts)


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(root.resolve(strict=True))
        return True
    except (ValueError, OSError):
        return False
