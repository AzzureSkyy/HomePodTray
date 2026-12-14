"""Encrypted-at-rest pyatv credential store.

Pairing credentials are wrapped with the Windows Data Protection API (DPAPI,
CRYPTPROTECT per-user scope) so the file can only be decrypted by the Windows
account that created it, on this machine. A plaintext pyatv.conf left behind by an
older version is migrated transparently on first load.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import logging
from ctypes import wintypes
from os import path

from pyatv.storage.file_storage import FileStorage

_LOGGER = logging.getLogger(__name__)

_MAGIC = b"HPT1"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01
_ENTROPY = b"HomePodTray-credentials"


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _DataBlob:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DataBlob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _call_dpapi(fn, data: bytes) -> bytes:
    inp, entropy, out = _blob(data), _blob(_ENTROPY), _DataBlob()
    if not fn(ctypes.byref(inp), None, ctypes.byref(entropy), None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), "DPAPI call failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def protect(data: bytes) -> bytes:
    return _MAGIC + _call_dpapi(ctypes.windll.crypt32.CryptProtectData, data)


def unprotect(data: bytes) -> bytes:
    return _call_dpapi(ctypes.windll.crypt32.CryptUnprotectData, data[len(_MAGIC):])


class ProtectedFileStorage(FileStorage):
    """pyatv FileStorage whose on-disk form is DPAPI-encrypted."""

    def __init__(self, filename: str, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(filename, loop)
        self._filename = filename
        self._migrate = False

    def _save_file(self, dumped: dict) -> None:
        payload = protect(json.dumps(dumped, separators=(",", ":")).encode("utf-8"))
        with open(self._filename, "wb") as fh:
            fh.write(base64.b64encode(payload))

    def _read_file(self) -> str:
        with open(self._filename, "rb") as fh:
            raw = fh.read()
        try:
            decoded = base64.b64decode(raw, validate=True)
        except (ValueError, TypeError):
            decoded = b""
        if decoded.startswith(_MAGIC):
            return unprotect(decoded).decode("utf-8")
        # Legacy plaintext file from 1.0 – re-written encrypted once loaded.
        _LOGGER.info("Migrating plaintext credential store to encrypted form")
        text = raw.decode("utf-8")
        json.loads(text)
        self._migrate = True
        return text

    async def load(self) -> None:
        if not path.exists(self._filename):
            return
        await super().load()
        if self._migrate:
            self._migrate = False
            self.update_hash({})  # force has_changed() so save() rewrites the file
            await self.save()

    def __str__(self) -> str:
        return f"ProtectedFileStorage:{self._filename}"
