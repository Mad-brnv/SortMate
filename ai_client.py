from __future__ import annotations

import json
import re
import threading
import time
from typing import Any, Callable
from urllib.parse import urljoin

import requests

from gemini_client_types import TaskCancelled

LogFn = Callable[[str], None]


class APIError(RuntimeError):
    pass


def extract_json(text: str) -> dict[str, Any]:
    text = str(text or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start < 0 or end <= start:
            raise APIError("Модель вернула ответ без JSON-объекта.")
        data = json.loads(text[start:end + 1])
    if not isinstance(data, dict) or not isinstance(data.get("actions"), list):
        raise APIError("В JSON-ответе отсутствует массив actions.")
    if "folder_actions" in data and not isinstance(data["folder_actions"], list):
        raise APIError("Поле folder_actions должно быть массивом.")
    return data


def _url(base_url: str, suffix: str) -> str:
    base = base_url.strip().rstrip("/")
    if not base:
        raise APIError("Не указан API host/base URL.")
    if base.endswith(suffix):
        return base
    return base + suffix


def _thinking_value(profile: dict[str, Any]) -> str:
    value = str(profile.get("thinking", "default")).lower()
    return value if value in {"low", "medium", "high"} else "default"


def _request_openai(profile: dict[str, Any], api_key: str, system_prompt: str, user_payload: dict[str, Any], timeout: tuple[int, int]) -> str:
    url = _url(str(profile.get("base_url", "")), "/chat/completions")
    body: dict[str, Any] = {
        "model": str(profile.get("model", "")).strip(),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
        ],
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    effort = _thinking_value(profile)
    if effort != "default":
        body["reasoning_effort"] = effort
    headers = {"Content-Type": "application/json"}
    if api_key.strip():
        headers["Authorization"] = f"Bearer {api_key}"
    response = requests.post(url, headers=headers, json=body, timeout=timeout)
    if response.status_code >= 400:
        raise APIError(f"HTTP {response.status_code}: {_error_message(response)}")
    data = response.json()
    choices = data.get("choices") or []
    if not choices:
        raise APIError("OpenAI-compatible API не вернул choices.")
    content = choices[0].get("message", {}).get("content", "")
    if isinstance(content, list):
        content = "".join(str(x.get("text", "")) for x in content if isinstance(x, dict))
    if not str(content).strip():
        raise APIError("OpenAI-compatible API вернул пустой текст.")
    return str(content)


def _request_gemini(profile: dict[str, Any], api_key: str, system_prompt: str, user_payload: dict[str, Any], timeout: tuple[int, int]) -> str:
    base = str(profile.get("base_url", "https://generativelanguage.googleapis.com/v1beta")).rstrip("/")
    model = str(profile.get("model", "")).strip()
    if not model:
        raise APIError("Не указана модель Gemini.")
    if ":generateContent" in base:
        url = base
    else:
        url = f"{base}/models/{model}:generateContent"
    generation: dict[str, Any] = {"responseMimeType": "application/json"}
    effort = _thinking_value(profile)
    if effort != "default":
        # Current Gemini 3 / 3.5 REST models use thinkingLevel, not thinkingBudget.
        generation["thinkingConfig"] = {"thinkingLevel": effort.upper()}
    body = {
        "systemInstruction": {"parts": [{"text": system_prompt}]},
        "contents": [{"role": "user", "parts": [{"text": json.dumps(user_payload, ensure_ascii=False)}]}],
        "generationConfig": generation,
    }
    response = requests.post(url, headers={"x-goog-api-key": api_key, "Content-Type": "application/json"}, json=body, timeout=timeout)
    if response.status_code >= 400:
        raise APIError(f"HTTP {response.status_code}: {_error_message(response)}")
    data = response.json()
    candidates = data.get("candidates") or []
    if not candidates:
        raise APIError("Gemini не вернул candidates.")
    parts = candidates[0].get("content", {}).get("parts", [])
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict))
    if not text.strip():
        raise APIError("Gemini вернул пустой ответ.")
    return text


def _request_anthropic(profile: dict[str, Any], api_key: str, system_prompt: str, user_payload: dict[str, Any], timeout: tuple[int, int]) -> str:
    base = str(profile.get("base_url", "https://api.anthropic.com")).rstrip("/")
    if base.endswith("/v1/messages"):
        url = base
    elif base.endswith("/v1"):
        url = base + "/messages"
    else:
        url = base + "/v1/messages"
    body: dict[str, Any] = {
        "model": str(profile.get("model", "")).strip(),
        "max_tokens": 8192,
        "system": system_prompt,
        "messages": [{"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)}],
    }
    if not body["model"]:
        raise APIError("Не указана модель Anthropic.")
    effort = _thinking_value(profile)
    if effort in {"medium", "high"}:
        budget = 4096 if effort == "medium" else 8192
        body["max_tokens"] = budget + 4096
        body["thinking"] = {"type": "enabled", "budget_tokens": budget}
    response = requests.post(url, headers={
        "x-api-key": api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }, json=body, timeout=timeout)
    if response.status_code >= 400:
        raise APIError(f"HTTP {response.status_code}: {_error_message(response)}")
    data = response.json()
    text = "".join(str(item.get("text", "")) for item in data.get("content", []) if item.get("type") == "text")
    if not text.strip():
        raise APIError("Anthropic Messages API вернул пустой текст.")
    return text


def _error_message(response: requests.Response) -> str:
    try:
        data = response.json()
        err = data.get("error", data)
        if isinstance(err, dict):
            return str(err.get("message") or err.get("detail") or err)[:500]
        return str(err)[:500]
    except Exception:
        return response.text[:500]


def _request_profile(profile: dict[str, Any], api_key: str, system_prompt: str, payload: dict[str, Any]) -> str:
    protocol = str(profile.get("protocol", "OpenAI-compatible"))
    timeout = (20, 180)
    if protocol == "Gemini REST":
        return _request_gemini(profile, api_key, system_prompt, payload, timeout)
    if protocol == "Anthropic Messages":
        return _request_anthropic(profile, api_key, system_prompt, payload, timeout)
    return _request_openai(profile, api_key, system_prompt, payload, timeout)


def _wait_cycle(stop_event: threading.Event | None, log: LogFn, seconds: int = 15) -> None:
    log(f"Все активные API-профили завершились ошибкой. Ожидание {seconds} секунд, затем новый круг с профиля №1.")
    for remaining in range(seconds, 0, -1):
        if stop_event is not None and stop_event.is_set():
            raise TaskCancelled("Операция остановлена пользователем во время ожидания API.")
        log(f"Ожидание следующего круга API: {remaining} сек.")
        if stop_event is not None:
            if stop_event.wait(1):
                raise TaskCancelled("Операция остановлена пользователем во время ожидания API.")
        else:
            time.sleep(1)


def request_plan(
    files: list[dict[str, Any]],
    folders: list[dict[str, Any]],
    system_prompt: str,
    profiles: list[dict[str, Any]],
    keys: list[str],
    log: LogFn = print,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    def usable(profile: dict[str, Any], key: str) -> bool:
        protocol = str(profile.get("protocol", "OpenAI-compatible"))
        needs_key = protocol in {"Gemini REST", "Anthropic Messages"}
        return bool(profile.get("enabled") and profile.get("base_url") and profile.get("model") and (key.strip() or not needs_key))

    active = [i for i, (p, key) in enumerate(zip(profiles, keys)) if usable(p, key)]
    if not active:
        raise APIError("Нет активного API-профиля с заполненными ключом, host и моделью. Проверь вкладку «ИИ и API».")
    expected_files = {str(f["path"]).replace("\\", "/") for f in files}
    expected_folders = {str(f["path"]).replace("\\", "/") for f in folders}
    payload = {
        "files": files,
        "existing_folders": folders,
        "important_policy": "Use the existing folder tree first. Never invent a duplicate category. Missing confidence means keep.",
        "output_contract": "Return JSON with actions and folder_actions arrays.",
    }
    cycle = 0
    while True:
        if stop_event is not None and stop_event.is_set():
            raise TaskCancelled("Операция остановлена пользователем.")
        cycle += 1
        log(f"API: начат круг №{cycle}; доступно профилей: {len(active)}.")
        for idx, profile in enumerate(profiles):
            slot = idx + 1
            if stop_event is not None and stop_event.is_set():
                raise TaskCancelled("Операция остановлена пользователем.")
            if not profile.get("enabled"):
                log(f"API-профиль №{slot} выключен — пропуск.")
                continue
            key = keys[idx] if idx < len(keys) else ""
            if not key.strip() and str(profile.get("protocol")) in {"Gemini REST", "Anthropic Messages"}:
                log(f"API-профиль №{slot} ({profile.get('name')}) требует ключ — пропуск.")
                continue
            log(f"API: запрос через профиль №{slot} «{profile.get('name')}», протокол {profile.get('protocol')}, модель {profile.get('model')}.")
            try:
                raw = _request_profile(profile, key, system_prompt, payload)
                parsed = extract_json(raw)
                returned_files = {str(x.get("path", "")).replace("\\", "/") for x in parsed["actions"] if isinstance(x, dict)}
                missing = expected_files - returned_files
                if missing:
                    raise APIError(f"Не получены действия для {len(missing)} файлов: {', '.join(sorted(missing)[:5])}")
                for item in parsed.get("folder_actions", []):
                    if not isinstance(item, dict):
                        continue
                    path = str(item.get("path", "")).replace("\\", "/")
                    if path not in expected_folders:
                        raise APIError(f"Модель вернула неизвестную папку: {path}")
                log(f"API: профиль №{slot} успешно завершил анализ; действий по файлам: {len(parsed['actions'])}, по папкам: {len(parsed.get('folder_actions', []))}.")
                return parsed
            except Exception as exc:
                if isinstance(exc, TaskCancelled):
                    raise
                log(f"API: ошибка профиля №{slot} «{profile.get('name')}»: {type(exc).__name__}: {str(exc)[:450]}. Немедленно переключаюсь на следующий профиль.")
        _wait_cycle(stop_event, log, 15)
