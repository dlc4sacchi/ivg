"""Where ivg keeps keys, its job list, caches and output."""

from __future__ import annotations

import datetime as dt
import os
import socket
from pathlib import Path


class IvgError(Exception):
    """An error meant for the agent: the message says what to do."""

    def __init__(self, message: str, code: str = "error", **extra):
        super().__init__(message)
        self.code = code
        self.extra = extra


def config_dir() -> Path:
    return Path(os.environ.get("IVG_CONFIG_DIR") or Path.home() / ".config" / "ivg")


def data_dir() -> Path:
    path = Path(os.environ.get("IVG_DATA_DIR") or Path.home() / ".local" / "share" / "ivg")
    path.mkdir(parents=True, exist_ok=True)
    return path


def cache_dir() -> Path:
    path = data_dir() / "cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def lock_dir() -> Path:
    path = data_dir() / "locks"
    path.mkdir(parents=True, exist_ok=True)
    return path


def db_path() -> Path:
    return data_dir() / "jobs.db"


def output_root() -> Path:
    return Path(os.environ.get("IVG_OUTPUT_DIR") or Path.home() / "ivg-output")


def default_output_dir() -> Path:
    return output_root() / dt.date.today().isoformat()


def gws_command() -> str:
    """The Google Workspace CLI used for KovAPI reference links.

    `IVG_GWS_COMMAND`, else the first line of `~/.config/ivg/gws-command`, else `gws`.
    """
    value = os.environ.get("IVG_GWS_COMMAND", "").strip()
    path = config_dir() / "gws-command"
    if not value and path.is_file():
        value = (path.read_text(encoding="utf-8").strip().splitlines() or [""])[0].strip()
    return value or "gws"


def _read_secret(names: list[str], env: str) -> str | None:
    value = os.environ.get(env, "").strip()
    if value:
        return value
    for name in names:
        path = config_dir() / name
        if path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
    return None


def openpix_key() -> str:
    host = socket.gethostname().split(".")[0]
    key = _read_secret([f"openpix-key-{host}", "openpix-key"], "IVG_OPENPIX_KEY")
    if not key:
        raise IvgError(
            f"No OpenPix key. Put it in {config_dir()}/openpix-key-{host} (mode 600).",
            code="no_key",
        )
    return key


def kovapi_key() -> str:
    key = _read_secret(["kovapi-key"], "IVG_KOVAPI_KEY")
    if not key:
        raise IvgError(
            f"No KovAPI key. Put it in {config_dir()}/kovapi-key (mode 600).",
            code="no_key",
        )
    return key


def has_kovapi_key() -> bool:
    return _read_secret(["kovapi-key"], "IVG_KOVAPI_KEY") is not None
