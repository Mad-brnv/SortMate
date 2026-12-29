from __future__ import annotations

import base64
import fnmatch
import hashlib
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

import requests

from config import HARD_EXCLUDED_DIRS, SettingsStore, StateStore
from path_safety import is_excluded, is_included, is_linklike, lines
from secret_store import get_github_token

API = "https://api.github.com"
LogFn = Callable[[str], None]


def _blob_sha(data: bytes) -> str:
    return hashlib.sha1(f"blob {len(data)}\0".encode("ascii") + data).hexdigest()


class GitHubSync:
    def __init__(self, settings: SettingsStore, state: StateStore, log: LogFn = print,
                 stop_event: threading.Event | None = None):
        self.settings, self.state, self.log, self.stop_event = settings, state, log, stop_event
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        })

    def _check_cancelled(self) -> None:
        if self.stop_event is not None and self.stop_event.is_set():
            from gemini_client_types import TaskCancelled
            raise TaskCancelled("Операция остановлена пользователем.")

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        self._check_cancelled()
        token = get_github_token()
        if not token:
            raise RuntimeError("Не сохранён GitHub Personal Access Token.")
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.log(f"GitHub API: {method} {path}.")
        response = self.session.request(method, API + path, timeout=(20, 120), **kwargs)
        if response.status_code >= 400:
            try:
                message = response.json().get("message", response.text[:400])
            except Exception:
                message = response.text[:400]
            self.log(f"GitHub API: HTTP {response.status_code}: {str(message)[:400]}.")
            raise RuntimeError(f"GitHub API HTTP {response.status_code}: {message}")
        self.log(f"GitHub API: успешно, HTTP {response.status_code}.")
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()

    def sync(self) -> dict[str, Any]:
        d = self.settings.data
        root = Path(str(d.get("root_folder", "")).strip()).expanduser().resolve(strict=True)
        hard_names = {x.casefold() for x in HARD_EXCLUDED_DIRS}
        if any(part.casefold() in hard_names for part in root.parts):
            raise RuntimeError("Нельзя синхронизировать системную/защищённую папку или папку внутри неё.")
        owner = str(d.get("github_owner", "")).strip()
        repo = str(d.get("github_repo", "")).strip()
        branch = str(d.get("github_branch", "main")).strip() or "main"
        if not owner or not repo:
            raise RuntimeError("Заполни владельца и имя GitHub-репозитория.")
        include = lines(str(d.get("github_include_folders", "")))
        exclude = lines(str(d.get("github_exclude_folders", "")))
        extensions = {x.casefold() if x.startswith(".") else "." + x.casefold() for x in lines(str(d.get("github_exclude_extensions", "")))}
        max_size = max(1, int(d.get("github_max_file_mb", 20))) * 1024 * 1024

        local: dict[str, Path] = {}
        self.log("GitHub: обхожу корневую папку и применяю отдельные GitHub-фильтры.")
        for current, dirs, files in os.walk(root, topdown=True, followlinks=False):
            self._check_cancelled()
            cur = Path(current)
            kept = []
            for dirname in dirs:
                path = cur / dirname
                rel = path.relative_to(root).as_posix()
                if is_linklike(path) or is_excluded(rel, exclude, set()):
                    self.log(f"GitHub: исключена папка {rel}.")
                    continue
                kept.append(dirname)
            dirs[:] = kept
            for filename in files:
                self._check_cancelled()
                path = cur / filename
                try:
                    if is_linklike(path) or not path.is_file():
                        continue
                    rel = path.relative_to(root).as_posix()
                    if is_excluded(rel, exclude, extensions) or not is_included(rel, include):
                        continue
                    local[rel] = path
                except OSError:
                    continue

        self.log(f"GitHub: после фильтров выбрано файлов: {len(local)}.")
        for rel, path in local.items():
            size = path.stat().st_size
            if size > max_size:
                raise RuntimeError(f"Файл {rel} ({size // (1024*1024)} МБ) больше лимита {max_size // (1024*1024)} МБ. Коммит не создавался.")

        repo_base = f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}"
        info = self._request("GET", repo_base)
        if not info.get("private", False):
            raise RuntimeError("Репозиторий не отмечен как Private. Загрузка отменена.")
        encoded_branch = quote(branch, safe="")
        ref = self._request("GET", f"{repo_base}/git/ref/heads/{encoded_branch}")
        parent_sha = ref["object"]["sha"]
        parent = self._request("GET", f"{repo_base}/git/commits/{parent_sha}")
        base_tree_sha = parent["tree"]["sha"]
        tree_resp = self._request("GET", f"{repo_base}/git/trees/{base_tree_sha}", params={"recursive": "1"})
        if tree_resp.get("truncated"):
            raise RuntimeError("GitHub вернул усечённое дерево; синхронизация прервана без коммита.")
        remote = {x["path"]: x for x in tree_resp.get("tree", []) if x.get("type") == "blob"}

        previous_root = str(self.state.data.get("github_root_folder", ""))
        managed = set(self.state.data.get("github_managed_paths", []))
        if previous_root and previous_root != str(root):
            self.log("GitHub: корневая папка изменилась; прежние объекты не считаются управляемыми и сохраняются.")
            managed = set()
        local_paths = set(local)

        # Keep repository files that were not managed by SortMate.
        entries: list[dict[str, str]] = [
            {"path": path, "mode": item.get("mode", "100644"), "type": "blob", "sha": item["sha"]}
            for path, item in remote.items() if path not in managed and path not in local_paths
        ]
        changed_count = 0
        unchanged_count = 0
        self.log("GitHub: сравниваю содержимое локальных файлов с текущим деревом.")
        for index, (rel, path) in enumerate(sorted(local.items()), 1):
            self._check_cancelled()
            data = path.read_bytes()
            old = remote.get(rel)
            if old and old.get("sha") == _blob_sha(data):
                blob_sha = old["sha"]
                unchanged_count += 1
                self.log(f"GitHub: без изменений — {rel}.")
            else:
                self.log(f"GitHub: создаю blob {index}/{len(local)} — {rel} ({len(data)} байт).")
                blob = self._request("POST", f"{repo_base}/git/blobs", json={
                    "content": base64.b64encode(data).decode("ascii"), "encoding": "base64",
                })
                blob_sha = blob["sha"]
                changed_count += 1
            entries.append({"path": rel, "mode": "100644", "type": "blob", "sha": blob_sha})

        deleted_count = len((managed & set(remote)) - local_paths)
        if changed_count == 0 and deleted_count == 0:
            self.log("GitHub: отличий нет; коммит не требуется.")
            self.state.data["github_managed_paths"] = sorted(local_paths)
            self.state.data["github_root_folder"] = str(root)
            self.state.save()
            return {"uploaded": 0, "deleted": 0, "unchanged": unchanged_count, "commit": parent_sha}

        self._check_cancelled()
        self.log(f"GitHub: создаю tree — обновлено {changed_count}, удалено из текущего снимка {deleted_count}.")
        new_tree = self._request("POST", f"{repo_base}/git/trees", json={"tree": entries})
        timestamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
        new_commit = self._request("POST", f"{repo_base}/git/commits", json={
            "message": f"SortMate backup: {timestamp}", "tree": new_tree["sha"], "parents": [parent_sha],
        })
        self._check_cancelled()
        self._request("PATCH", f"{repo_base}/git/refs/heads/{encoded_branch}", json={"sha": new_commit["sha"], "force": False})
        self.state.data["github_managed_paths"] = sorted(local_paths)
        self.state.data["github_root_folder"] = str(root)
        self.state.save()
        self.log(f"GitHub: синхронизация завершена. Коммит {new_commit['sha']}; изменено/добавлено {changed_count}, удалено из снимка SortMate {deleted_count}, без изменений {unchanged_count}.")
        return {"uploaded": changed_count, "deleted": deleted_count, "unchanged": unchanged_count, "commit": new_commit["sha"]}
