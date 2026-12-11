"""Small remembered choices of the user (not secrets): a JSON file in Ferry's config folder."""

from __future__ import annotations

import json

from .paths import config_dir


def _file():
    return config_dir() / "prefs.json"


def get(key: str, default=None):
    try:
        return json.loads(_file().read_text()).get(key, default)
    except (OSError, ValueError):
        return default


def put(key: str, value) -> None:
    try:
        data = json.loads(_file().read_text())
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    data[key] = value
    try:
        _file().parent.mkdir(parents=True, exist_ok=True)
        tmp = _file().with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1))
        tmp.replace(_file())
    except OSError:
        pass   # a preference that isn't saved is not worth an error
