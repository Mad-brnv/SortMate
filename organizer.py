from __future__ import annotations

import os
import shutil
import threading
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ai_client import request_plan
from config import HARD_EXCLUDED_DIRS, TRASH_ROOT, SettingsStore, StateStore
from path_safety import is_excluded, is_included, is_linklike, is_within, lines, normalize_relative_path
from readers import read_file_summary
from secret_store import get_profile_key

LogFn = Callable[[str], None]


def signature(path: Path) -> dict[str, int]:
    st = path.stat()
    return {"mtime_ns": int(st.st_mtime_ns), "size": int(st.st_size)}


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for n in range(2, 10000):
        candidate = path.with_name(f"{stem} ({n}){suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"Не удалось подобрать свободное имя для {path}")


def _same_ext(source: Path, dest: Path) -> bool:
    return source.suffix.casefold() == dest.suffix.casefold()


class FileOrganizer:
    def __init__(self, settings: SettingsStore, state: StateStore, log: LogFn = print,
                 stop_event: threading.Event | None = None):
        self.settings, self.state, self.log, self.stop_event = settings, state, log, stop_event

    def _check_cancelled(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            from gemini_client_types import TaskCancelled
            raise TaskCancelled("Операция остановлена пользователем.")

    def _root(self) -> Path:
        value = str(self.settings.data.get("root_folder", "")).strip()
        if not value:
            raise RuntimeError("Сначала выбери корневую папку во вкладке «Работа».")
        root = Path(value).expanduser().resolve(strict=True)
        protected_names = {x.casefold() for x in HARD_EXCLUDED_DIRS}
        if any(part.casefold() in protected_names for part in root.parts):
            raise RuntimeError("Нельзя выбрать системную/защищённую папку или папку внутри неё в качестве корня сортировки.")
        if not root.is_dir():
            raise RuntimeError("Выбранный корень не является папкой.")
        return root

    def _rules(self) -> tuple[list[str], list[str], set[str]]:
        d = self.settings.data
        include = lines(str(d.get("sort_include_folders", "")))
        exclude = lines(str(d.get("sort_exclude_folders", "")))
        extensions = {x.casefold() if x.startswith(".") else "." + x.casefold()
                      for x in lines(str(d.get("sort_exclude_extensions", "")))}
        return include, exclude, extensions

    def _collect(self, root: Path) -> tuple[dict[str, Path], dict[str, dict[str, Any]]]:
        include, exclude, extensions = self._rules()
        selected: dict[str, Path] = {}
        directories: dict[str, dict[str, Any]] = {}
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            self._check_cancelled()
            current_path = Path(current)
            rel_dir = current_path.relative_to(root).as_posix()
            if rel_dir != ".":
                directories[rel_dir] = {"path": rel_dir, "file_count": 0, "subfolder_count": 0, "sample_files": []}
            kept_dirs: list[str] = []
            for dirname in dirs:
                dpath = current_path / dirname
                rel = dpath.relative_to(root).as_posix()
                if is_linklike(dpath) or is_excluded(rel, exclude, set()):
                    self.log(f"Защищённая/исключённая папка — полностью пропускаю: {rel}.")
                    continue
                kept_dirs.append(dirname)
                parent_rel = current_path.relative_to(root).as_posix()
                if parent_rel in directories:
                    directories[parent_rel]["subfolder_count"] += 1
            dirs[:] = kept_dirs

            for filename in files:
                self._check_cancelled()
                path = current_path / filename
                try:
                    if is_linklike(path) or not path.is_file():
                        continue
                    rel = path.relative_to(root).as_posix()
                    if is_excluded(rel, exclude, extensions):
                        continue
                    if not is_included(rel, include):
                        continue
                    selected[rel] = path
                    if rel_dir in directories:
                        directories[rel_dir]["file_count"] += 1
                        if len(directories[rel_dir]["sample_files"]) < 6:
                            directories[rel_dir]["sample_files"].append(filename)
                except OSError:
                    continue

        # Also include the root itself as context, but never suggest moving it.
        directories = {k: v for k, v in directories.items() if is_included(k, include) or not include}
        for entry in directories.values():
            entry["folder_type"] = "empty" if entry["file_count"] == 0 and entry["subfolder_count"] == 0 else "contains items"
        return selected, directories

    def _profile_context(self) -> tuple[list[dict[str, Any]], list[str]]:
        profiles = self.settings.data.get("api_profiles", [])
        keys = [
            get_profile_key(i, legacy_fallback=(str(profiles[i].get("protocol", "")) == "Gemini REST"))
            for i in range(5)
        ]
        normalized: list[dict[str, Any]] = []
        for i in range(5):
            p = dict(profiles[i]) if i < len(profiles) else {}
            if p.get("enabled") and (not p.get("base_url") or not p.get("model")):
                self.log(f"API-профиль №{i + 1} включён, но host/model не заполнен; он будет пропущен.")
                p["enabled"] = False
            normalized.append(p)
        return normalized, keys

    def _trash_file(self, root: Path, source: Path, relative: str) -> Path:
        destination = root / TRASH_ROOT / "Files" / Path(relative)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination = unique_path(destination)
        shutil.move(str(source), str(destination))
        return destination

    def _apply_folder_actions(self, root: Path, folder_actions: dict[str, dict[str, Any]]) -> int:
        if not self.settings.data.get("allow_ai_empty_folder_trash", True):
            self.log("Перемещение пустых папок в .trash выключено настройкой.")
            return 0
        moved = 0
        for rel, item in sorted(folder_actions.items(), key=lambda pair: pair[0].count("/"), reverse=True):
            self._check_cancelled()
            if str(item.get("action", "keep")) != "trash_if_empty":
                continue
            try:
                relative = normalize_relative_path(rel)
                if relative.parts[0].casefold() in {x.casefold() for x in HARD_EXCLUDED_DIRS}:
                    self.log(f"Запрещено перемещать защищённую папку: {rel}.")
                    continue
                source = root / relative
                if not source.is_dir() or is_linklike(source) or not is_within(source, root):
                    continue
                try:
                    next(source.iterdir())
                    self.log(f"Папка осталась на месте: {rel} — после сортировки она не пустая.")
                    continue
                except StopIteration:
                    pass
                destination = root / TRASH_ROOT / "Folders" / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination = unique_path(destination)
                shutil.move(str(source), str(destination))
                moved += 1
                self.log(f"Пустая ненужная папка перемещена в корзину: {rel} → {destination.relative_to(root).as_posix()}. {item.get('reason', '')}")
            except Exception as exc:
                self.log(f"Не удалось переместить пустую папку {rel}: {type(exc).__name__}: {exc}")
        return moved

    def scan_and_organize(self, force_full: bool = False) -> dict[str, int]:
        self._check_cancelled()
        root = self._root()
        current_root = str(root)
        if self.state.data.get("root_folder") and self.state.data.get("root_folder") != current_root:
            self.log("Корневая папка изменилась: сбрасываю сигнатуры предыдущего хранилища.")
            self.state.data["files"] = {}
        self.state.data["root_folder"] = current_root
        scope_options = {
            "include": self.settings.data.get("sort_include_folders", ""),
            "exclude": self.settings.data.get("sort_exclude_folders", ""),
            "extensions": self.settings.data.get("sort_exclude_extensions", ""),
            "allow_ai_file_trash": self.settings.data.get("allow_ai_file_trash", True),
        }
        scope_hash = hashlib.sha256(json.dumps(scope_options, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
        if self.state.data.get("sort_scope_hash") and self.state.data.get("sort_scope_hash") != scope_hash:
            self.log("Фильтры сортировки изменились: сбрасываю сигнатуры, чтобы повторно проверить теперь разрешённые файлы.")
            self.state.data["files"] = {}
        self.state.data["sort_scope_hash"] = scope_hash

        self.log("Этап 1/6 — сканирование только выбранного корня и сбор структуры папок.")
        all_files, directories = self._collect(root)
        baseline: dict[str, Any] = self.state.data.setdefault("files", {})
        # Remove only paths no longer present in the selected (non-excluded) scope.
        for old in list(baseline):
            if old not in all_files:
                old_path = root / old
                if not old_path.exists():
                    baseline.pop(old, None)

        changed: list[tuple[str, Path, dict[str, int]]] = []
        for rel, path in sorted(all_files.items()):
            self._check_cancelled()
            try:
                sig = signature(path)
                if force_full or baseline.get(rel) != sig:
                    changed.append((rel, path, sig))
            except OSError as exc:
                self.log(f"Не удалось прочитать метаданные {rel}: {exc}")
        mode = "ПОЛНАЯ пересортировка" if force_full else "Инкрементальная проверка"
        root_folder_names = {
            p.name.casefold() for p in root.iterdir()
            if p.is_dir() and not is_linklike(p) and p.name.casefold() not in {x.casefold() for x in HARD_EXCLUDED_DIRS}
        }
        self.log(f"{mode}: файлов в области сортировки {len(all_files)}, новых/изменённых к анализу {len(changed)}, папок в контексте {len(directories)}.")
        for rel, path in all_files.items():
            try:
                sig = signature(path)
                file_state = "новый/изменённый" if force_full or baseline.get(rel) != sig else "без изменений"
                self.log(f"Обнаружен файл: {rel} | {sig['size']} байт | {file_state}.")
            except OSError as exc:
                self.log(f"Файл исчез во время сканирования: {rel}: {exc}")

        profiles, keys = self._profile_context()
        if not any(p.get("enabled") and p.get("base_url") and p.get("model") and (keys[i].strip() or p.get("protocol") == "OpenAI-compatible") for i, p in enumerate(profiles)):
            raise RuntimeError("Нет включённого API-профиля с ключом, host и моделью. Проверь вкладку «ИИ и API».")
        prompt = str(self.settings.data.get("system_prompt", "")).strip()
        if not prompt:
            raise RuntimeError("Системный промпт пуст.")
        self.log(f"Системный промпт загружен перед анализом. Активных API-профилей: {sum(1 for i,p in enumerate(profiles) if p.get('enabled') and p.get('base_url') and p.get('model') and (keys[i].strip() or p.get('protocol') == 'OpenAI-compatible'))}/5.")

        folder_actions: dict[str, dict[str, Any]] = {}
        moved = trashed = 0
        batch_size = max(1, min(20, int(self.settings.data.get("batch_size", 8))))
        max_bytes = max(1, int(self.settings.data.get("max_file_mb", 4))) * 1024 * 1024
        batches = [changed[i:i + batch_size] for i in range(0, len(changed), batch_size)]

        # Empty-folder-only analysis is still possible when there are no modified files.
        if not batches and directories and self.settings.data.get("allow_ai_empty_folder_trash", True):
            batches = [[]]
            self.log("Новых файлов нет; отдельно проверяю структуру пустых папок по решению ИИ.")
        elif not batches:
            self.log("Новых и изменённых файлов нет. Запрос к ИИ не требуется.")

        for batch_no, batch in enumerate(batches, 1):
            self._check_cancelled()
            payload_files: list[dict[str, Any]] = []
            initial: dict[str, tuple[Path, dict[str, int]]] = {}
            for rel, path, sig in batch:
                self._check_cancelled()
                self.log(f"Чтение файла только для анализа: {rel}.")
                kind, preview = read_file_summary(path, max_bytes)
                try:
                    modified = datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
                except OSError:
                    modified = "unknown"
                payload_files.append({
                    "path": rel, "name": path.name, "extension": path.suffix.lower(),
                    "size_bytes": sig["size"], "modified": modified,
                    "content_kind": kind, "content_preview": preview,
                })
                initial[rel] = (path, sig)
                self.log(f"Прочитан файл: {rel} | формат: {kind} | символов предпросмотра: {len(preview)}.")

            folder_context = list(directories.values())[:400]
            self.log(f"Этап 2/6 — передаю структуру существующих папок ({len(folder_context)}) и пакет {batch_no}/{len(batches)} ({len(batch)} файлов) модели.")
            self.log("Этап 3/6 — модель должна сначала выбрать подходящую существующую папку и только при реальной необходимости предложить новую.")
            plan = request_plan(payload_files, folder_context, prompt, profiles, keys, self.log, self.stop_event)
            actions_by_path = {
                str(x.get("path", "")).replace("\\", "/"): x
                for x in plan.get("actions", []) if isinstance(x, dict)
            }
            for item in plan.get("folder_actions", []):
                if isinstance(item, dict):
                    path = str(item.get("path", "")).replace("\\", "/")
                    if path in directories:
                        folder_actions[path] = item
            self.log(f"Резюме решения ИИ: {str(plan.get('summary', 'не предоставлено'))[:500]}")
            self.log(f"Этап 4/6 — локальная проверка и применение действий пакета {batch_no}.")

            for rel, (source, original_sig) in initial.items():
                self._check_cancelled()
                action_data = actions_by_path.get(rel, {"action": "keep"})
                action = str(action_data.get("action", "keep")).lower()
                reason = str(action_data.get("reason", ""))[:300]
                self.log(f"Решение по файлу: {rel} | {action} | {reason or 'без обоснования'}.")
                try:
                    if not source.exists() or is_linklike(source) or not is_within(source, root):
                        self.log(f"Пропуск {rel}: исходный файл исчез, стал ссылкой или вышел из корня.")
                        continue
                    if signature(source) != original_sig:
                        self.log(f"Пропуск {rel}: файл изменился во время анализа; проверится в следующий раз.")
                        continue
                    if action in {"trash", "delete"}:
                        if not self.settings.data.get("allow_ai_file_trash", True):
                            self.log(f"Перемещение в .trash выключено; файл оставлен: {rel}.")
                            baseline[rel] = signature(source)
                            continue
                        destination = self._trash_file(root, source, rel)
                        baseline.pop(rel, None)
                        trashed += 1
                        self.log(f"Файл перемещён в корзину (без удаления): {rel} → {destination.relative_to(root).as_posix()}.")
                    elif action in {"move", "rename"}:
                        new_rel = normalize_relative_path(str(action_data.get("new_path", "")))
                        dest_rel = new_rel.as_posix()
                        if len(new_rel.parts) > 1 and new_rel.parts[0].casefold() not in root_folder_names and not self.settings.data.get("allow_new_top_level_folders", False):
                            raise ValueError(f"Новая корневая папка «{new_rel.parts[0]}» запрещена настройкой. Используй одну из существующих корневых папок или включи создание новых корневых папок.")
                        include, exclude, extensions = self._rules()
                        if is_excluded(dest_rel, exclude, extensions) or not is_included(dest_rel, include):
                            raise ValueError("Путь назначения попадает в исключения сортировки.")
                        if not _same_ext(source, new_rel):
                            raise ValueError("Расширение файла должно сохраняться.")
                        destination = root / new_rel
                        if not is_within(destination.parent, root):
                            raise ValueError("Путь назначения выходит за пределы корня.")
                        if destination.resolve(strict=False) == source.resolve(strict=True):
                            baseline[rel] = signature(source)
                            self.log(f"Путь не изменился: {rel}.")
                            continue
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        destination = unique_path(destination)
                        shutil.move(str(source), str(destination))
                        baseline.pop(rel, None)
                        new_key = destination.relative_to(root).as_posix()
                        baseline[new_key] = signature(destination)
                        moved += 1
                        self.log(f"Файл перемещён/переименован: {rel} → {new_key}.")
                    else:
                        baseline[rel] = signature(source)
                        if action != "keep":
                            self.log(f"Неизвестное действие {action!r}; безопасно оставляю файл на месте: {rel}.")
                        else:
                            self.log(f"Файл оставлен на месте: {rel}.")
                except Exception as exc:
                    self.log(f"Ошибка обработки {rel}: {type(exc).__name__}: {exc}. Файл останется для повторной проверки.")
            self.state.save()
            self.log(f"Локальное состояние сохранено после пакета: {min(batch_no * batch_size, len(changed))}/{len(changed)}.")

        self._check_cancelled()
        self.log("Этап 5/6 — проверяю папки, которые ИИ счёл ненужными. В корзину отправляются только реально пустые папки.")
        folder_moved = self._apply_folder_actions(root, folder_actions)
        self.state.save()
        self.log(f"Этап 6/6 — сортировка завершена: просмотрено {len(all_files)}, анализировано {len(changed)}, перемещено {moved}, в .trash отправлено файлов {trashed}, пустых папок {folder_moved}.")
        return {"found": len(all_files), "changed": len(changed), "moved": moved, "trashed": trashed, "folders_trashed": folder_moved}
