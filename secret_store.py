from __future__ import annotations
SERVICE = "SortMate"


def _keyring():
    try:
        import keyring
        return keyring
    except ImportError as exc:
        raise RuntimeError("Не установлен keyring. Запустите run.bat.") from exc


def get_secret(name: str) -> str:
    try:
        return _keyring().get_password(SERVICE, name) or ""
    except Exception:
        return ""


def set_secret(name: str, value: str) -> None:
    kr = _keyring()
    if value:
        kr.set_password(SERVICE, name, value)
    else:
        try:
            kr.delete_password(SERVICE, name)
        except Exception:
            pass


def get_profile_key(index: int, legacy_fallback: bool = True) -> str:
    # Backward-compatible lookup for API keys saved by the first SortMate version.
    current = get_secret(f"api_profile_{index + 1}")
    if current or not legacy_fallback:
        return current
    return get_secret(f"gemini_key_{index + 1}")


def set_profile_key(index: int, value: str) -> None:
    set_secret(f"api_profile_{index + 1}", value)
    # Remove the legacy key too so that an explicit delete really clears the slot.
    set_secret(f"gemini_key_{index + 1}", "")


def get_github_token() -> str:
    return get_secret("github_token")
