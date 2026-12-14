"""Portable JSON configuration stored next to the executable (fallback: %LOCALAPPDATA%)."""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from . import APP_NAME

_LOGGER = logging.getLogger(__name__)

INSTALLED_MARKER = ".installed"

DEFAULTS: dict[str, Any] = {
    # identifier -> {"name": str, "model": str, ["volume": int]}  (no network addresses)
    "speakers": {},
    # identifiers currently selected as stream targets
    "active": [],
    "audio_device": None,  # loopback device name, None = system default
    "volume": 50,
    "autoconnect": False,
    # Only list HomePods (like the iOS AirPlay sheet filtered to Apple speakers).
    "homepod_only": True,
}

_SPEAKER_FIELDS = {"name", "model", "volume"}


def app_dir() -> Path:
    """Directory the app runs from (exe folder when frozen, project root otherwise)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _writable(directory: Path) -> bool:
    try:
        probe = directory / f".write_test_{os.getpid()}"
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def is_installed() -> bool:
    """True when the installer placed this copy (marker file next to the exe)."""
    return (app_dir() / INSTALLED_MARKER).exists()


def appdata_dir() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / APP_NAME


def _ensure_dir(directory: Path, attempts: int = 10) -> bool:
    """mkdir with retries; a folder being deleted by the uninstaller can briefly
    exist in a pending-delete state where exist_ok=True still raises."""
    for _ in range(attempts):
        try:
            directory.mkdir(parents=True, exist_ok=True)
            if directory.is_dir() and _writable(directory):
                return True
        except OSError:
            pass
        time.sleep(0.2)
    return False


def data_dir() -> Path:
    """Where config, credentials and logs live.

    Portable copies keep everything next to the exe; installed copies (or copies in a
    read-only folder) use %LOCALAPPDATA%\\HomePodTray, which the uninstaller removes.
    """
    portable = app_dir()
    if not is_installed() and _writable(portable):
        return portable
    fallback = appdata_dir()
    if _ensure_dir(fallback):
        return fallback
    last_resort = Path(tempfile.gettempdir()) / APP_NAME
    _ensure_dir(last_resort)
    _LOGGER.warning("Using temporary data dir %s", last_resort)
    return last_resort


class Config:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (data_dir() / f"{APP_NAME}.json")
        self._lock = threading.Lock()
        self._data: dict[str, Any] = dict(DEFAULTS)
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            with self.path.open("r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                self._data.update({k: loaded[k] for k in DEFAULTS if k in loaded})
            self._scrub_speakers()
        except (OSError, json.JSONDecodeError):
            _LOGGER.exception("Failed to read config %s", self.path)

    def _scrub_speakers(self) -> None:
        """Drop anything but name/model/volume (1.0 stored IP addresses)."""
        speakers = self._data.get("speakers") or {}
        dirty = False
        for entry in speakers.values():
            for key in [k for k in entry if k not in _SPEAKER_FIELDS]:
                entry.pop(key)
                dirty = True
        if dirty:
            self.save()

    def save(self) -> None:
        with self._lock:
            try:
                tmp = self.path.with_suffix(".tmp")
                with tmp.open("w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, indent=2)
                tmp.replace(self.path)
            except OSError:
                _LOGGER.exception("Failed to write config %s", self.path)

    def get(self, key: str) -> Any:
        return self._data.get(key, DEFAULTS.get(key))

    def set(self, key: str, value: Any, save: bool = True) -> None:
        self._data[key] = value
        if save:
            self.save()

    # -- saved speakers -----------------------------------------------------

    @property
    def speakers(self) -> dict[str, dict[str, Any]]:
        return dict(self._data.get("speakers") or {})

    def save_speaker(self, identifier: str, name: str, model: str) -> None:
        speakers = self._data.setdefault("speakers", {})
        entry = speakers.setdefault(identifier, {})
        entry.update({"name": name, "model": model})
        self.save()

    def set_speaker_volume(self, identifier: str, level: int) -> None:
        entry = self._data.setdefault("speakers", {}).get(identifier)
        if entry is not None:
            entry["volume"] = level
            self.save()

    def set_master_volume(self, level: int) -> None:
        self._data["volume"] = level
        for entry in (self._data.get("speakers") or {}).values():
            entry.pop("volume", None)
        self.save()

    def forget_speaker(self, identifier: str) -> None:
        self._data.setdefault("speakers", {}).pop(identifier, None)
        self.set_active([i for i in self.active if i != identifier], save=False)
        self.save()

    @property
    def active(self) -> list[str]:
        known = self._data.get("speakers") or {}
        return [i for i in (self._data.get("active") or []) if i in known]

    def set_active(self, identifiers: list[str], save: bool = True) -> None:
        self._data["active"] = list(dict.fromkeys(identifiers))
        if save:
            self.save()
