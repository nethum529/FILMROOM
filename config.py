import copy
import json
import os
from pathlib import Path
from typing import Any


CONFIG_ENV = "REEL_WATCHER_CONFIG"

DEFAULT_CONFIG: dict[str, Any] = {
    "collections": {},
    "lang": "en",
    "whisper_model": "",
    "output_format": "default",
    "include_comments": False,
    "cache_ttl_days": 30,
    "obsidian_vault": "",
    "vocal_separation": False,
}


def config_path() -> Path:
    configured = os.environ.get(CONFIG_ENV)
    if configured:
        return Path(configured).expanduser()
    return Path("~/.config/reel-watcher/config.json").expanduser()


def _with_defaults(config: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(DEFAULT_CONFIG)
    for key, value in config.items():
        if (
            isinstance(value, dict)
            and isinstance(merged.get(key), dict)
        ):
            merged[key].update(value)
        else:
            merged[key] = value
    return merged


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        config = copy.deepcopy(DEFAULT_CONFIG)
        save_config(config)
        return config

    with path.open("r", encoding="utf-8") as f:
        raw = json.load(f)

    if not isinstance(raw, dict):
        raise ValueError(f"Config file must contain a JSON object: {path}")

    return _with_defaults(raw)


def save_config(config: dict[str, Any]) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(_with_defaults(config), f, indent=2, sort_keys=True)
        f.write("\n")


def _parse_value(value: str) -> Any:
    stripped = value.strip()
    lowered = stripped.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered == "null":
        return None
    if stripped:
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            return value
        if isinstance(parsed, (dict, list, str, int, float, bool)) or parsed is None:
            return parsed
    return value


def set_config_value(key: str, value: str) -> Any:
    parts = [part for part in key.split(".") if part]
    if not parts:
        raise ValueError("Config key cannot be empty")

    config = load_config()
    cursor = config
    for part in parts[:-1]:
        existing = cursor.get(part)
        if existing is None:
            existing = {}
            cursor[part] = existing
        if not isinstance(existing, dict):
            raise ValueError(f"Config key '{part}' is not an object")
        cursor = existing

    parsed = _parse_value(value)
    cursor[parts[-1]] = parsed
    save_config(config)
    return parsed
