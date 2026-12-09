"""Load and validate the capture host configuration.

The real config lives in config.json (kept out of git because it holds
the capture token and the Gemini API key). config.json.example is the
template to copy from.
"""

import json
from pathlib import Path

DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent / "config.json"

_DETECTOR_DEFAULTS = {"stable_fraction": 0.55, "stable_seconds": 1.0}


class ConfigError(Exception):
    """The config file is missing or malformed."""


def load_config(path=None):
    """Read config.json, validate the required fields, return it as a dict."""
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not path.exists():
        raise ConfigError(
            f"Config file not found: {path}\n"
            "Copy config.json.example to config.json and fill it in."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc

    flask = data.get("flask") or {}
    if not flask.get("base_url"):
        raise ConfigError("config: flask.base_url is required")
    if not flask.get("capture_token"):
        raise ConfigError("config: flask.capture_token is required")

    model = data.get("model") or {}
    backend = model.get("backend", "color")
    if backend == "color":
        pass  # local colour detection; nothing to configure or key to hold
    elif backend == "groq":
        if not (model.get("groq") or {}).get("api_key"):
            raise ConfigError("config: model.groq.api_key is required")
    elif backend == "gemini":
        if not (model.get("gemini") or {}).get("api_key"):
            raise ConfigError("config: model.gemini.api_key is required")
    else:
        raise ConfigError(f"config: unsupported model backend '{backend}'")

    data["detector"] = {**_DETECTOR_DEFAULTS, **(data.get("detector") or {})}
    data.setdefault("save_captures", True)
    data.setdefault("notify_sound", True)
    data.setdefault("show_preview", True)
    data.setdefault("lap_times", True)
    return data
