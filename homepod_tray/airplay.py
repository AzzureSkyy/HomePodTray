"""AirPlay (pyatv) worker running its own asyncio loop on a background thread.

Supports any number of simultaneous speaker sessions sharing one desktop capture.
Each session reconnects independently with exponential backoff.
"""

from __future__ import annotations

import asyncio
import logging
import socket
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Callable, Optional

import pyatv
from pyatv import exceptions as pyexc
from pyatv.const import DeviceModel, PairingRequirement, Protocol
from pyatv.interface import BaseConfig, MediaMetadata
from pyatv.storage.file_storage import FileStorage

from . import APP_NAME
from .capture import LiveWavStream, LoopbackCapture, LoopbackDevice

_LOGGER = logging.getLogger(__name__)

STREAM_PROTOCOLS = {Protocol.RAOP, Protocol.AirPlay}
HOMEPOD_MODELS = {DeviceModel.HomePod, DeviceModel.HomePodMini}


@dataclass(frozen=True)
class Speaker:
    identifier: str
    name: str
    address: str
    model: str
    is_homepod: bool
    needs_pairing: bool
    needs_password: bool

    @staticmethod
    def from_config(conf: BaseConfig) -> "Speaker":
        raop = conf.get_service(Protocol.RAOP)
        airplay = conf.get_service(Protocol.AirPlay)
        services = [s for s in (raop, airplay) if s is not None]
        model = conf.device_info.model
        return Speaker(
            identifier=str(conf.identifier),
            name=conf.name,
            address=str(conf.address),
            model=conf.device_info.model_str or model.name,
            is_homepod=model in HOMEPOD_MODELS or "homepod" in (conf.device_info.model_str or "").lower(),
            needs_pairing=any(
                s.pairing == PairingRequirement.Mandatory and not s.credentials
                for s in services
            ),
            needs_password=any(s.requires_password and not s.password for s in services),
        )


class State:
    IDLE = "idle"
    CONNECTING = "connecting"
    STREAMING = "streaming"
    ERROR = "error"


class _Session:
    def __init__(self, identifier: str, address: Optional[str], name: str) -> None:
        self.identifier = identifier
        self.address = address
        self.name = name
        self.task: Optional[asyncio.Task] = None
        self.atv = None
        self.sink: Optional[LiveWavStream] = None
        self.state = State.IDLE
        self.detail = ""
        self.stop_requested = False


StateCallback = Callable[[str, str, str], None]  # identifier, state, detail


class AirPlayWorker:
    """Thread-safe facade over pyatv. All public methods may be called from any thread."""

    def __init__(
        self,
        storage_path: str,
        on_state: StateCallback,
        ask_pin: Callable[[str], Optional[str]],
    ) -> None:
        self._storage_path = storage_path
        self._on_state = on_state
        self._ask_pin = ask_pin
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="airplay-loop", daemon=True)
        self._storage: Optional[FileStorage] = None
        self._ready = threading.Event()

        self._sessions: dict[str, _Session] = {}
        self._capture: Optional[LoopbackCapture] = None
        self._audio_device: Optional[LoopbackDevice] = None
        self._volume = 50.0
        self._volumes: dict[str, float] = {}
        self.speakers: dict[str, Speaker] = {}

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        self._thread.start()
        self._ready.wait(10)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self._storage = FileStorage(self._storage_path, self.loop)
        self.loop.run_until_complete(self._load_storage())
        self._ready.set()
        self.loop.run_forever()

    async def _load_storage(self) -> None:
        try:
            await self._storage.load()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Could not load pyatv storage, starting fresh")

    def shutdown(self, timeout: float = 8.0) -> None:
        try:
            self.stop_all(timeout=timeout)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(timeout)

    def _submit(self, coro) -> Future:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def _set_state(self, session: _Session, state: str, detail: str = "") -> None:
        session.state = state
        session.detail = detail
        try:
            self._on_state(session.identifier, state, detail)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("State callback failed")

    # -- discovery ----------------------------------------------------------

    def scan(self, timeout: int = 5, hosts: Optional[list[str]] = None) -> list[Speaker]:
        return self._submit(self._scan(timeout, hosts)).result(timeout + 15)

    async def _scan(self, timeout: int, hosts: Optional[list[str]]) -> list[Speaker]:
        confs = await pyatv.scan(
            self.loop,
            timeout=timeout,
            protocol=STREAM_PROTOCOLS,
            hosts=hosts,
            storage=self._storage,
        )
        found = []
        for conf in confs:
            if conf.get_service(Protocol.RAOP) is None:
                continue
            speaker = Speaker.from_config(conf)
            self.speakers[speaker.identifier] = speaker
            found.append(speaker)
        found.sort(key=lambda s: (not s.is_homepod, s.name.lower()))
        _LOGGER.info("Scan found %d speaker(s): %s", len(found), [s.name for s in found])
        return found

    async def _find_config(
        self, identifier: str, address: Optional[str], timeout: int = 5
    ) -> Optional[BaseConfig]:
        # Unicast probe of the last known address is much faster than a full mDNS scan.
        if address:
            try:
                confs = await pyatv.scan(
                    self.loop, timeout=2, hosts=[address], storage=self._storage
                )
            except Exception:  # noqa: BLE001
                confs = []
            for conf in confs:
                if conf.identifier == identifier or identifier in conf.all_identifiers:
                    return conf
        confs = await pyatv.scan(
            self.loop, timeout=timeout, identifier=identifier, storage=self._storage
        )
        return confs[0] if confs else None

    # -- credentials --------------------------------------------------------

    def set_password(
        self, identifier: str, address: Optional[str], password: Optional[str]
    ) -> bool:
        return self._submit(self._set_password(identifier, address, password)).result(30)

    async def _set_password(
        self, identifier: str, address: Optional[str], password: Optional[str]
    ) -> bool:
        conf = await self._find_config(identifier, address)
        if conf is None:
            return False
        settings = await self._storage.get_settings(conf)
        settings.protocols.raop.password = password or None
        settings.protocols.airplay.password = password or None
        await self._storage.save()
        return True

    def pair(self, identifier: str, address: Optional[str]) -> tuple[bool, str]:
        return self._submit(self._pair(identifier, address)).result(300)

    async def _pair(self, identifier: str, address: Optional[str]) -> tuple[bool, str]:
        conf = await self._find_config(identifier, address)
        if conf is None:
            return False, "Speaker not found on the network."

        paired_any = False
        for protocol in (Protocol.AirPlay, Protocol.RAOP):
            service = conf.get_service(protocol)
            if service is None or service.pairing in (
                PairingRequirement.NotNeeded,
                PairingRequirement.Unsupported,
            ):
                continue
            if service.pairing == PairingRequirement.Disabled:
                return (
                    False,
                    f"{protocol.name} pairing is disabled on the speaker.\n\n"
                    "For a HomePod open the Home app, pick the speaker, and set "
                    "'Allow Speaker & TV Access' to 'Everyone' or "
                    "'Anyone on the Same Network'.",
                )
            if service.credentials:
                paired_any = True
                continue

            pairing = await pyatv.pair(conf, protocol, self.loop, storage=self._storage)
            try:
                await pairing.begin()
                if pairing.device_provides_pin:
                    pin = await self.loop.run_in_executor(
                        None, self._ask_pin, f"Enter the PIN shown by {conf.name}"
                    )
                    if not pin:
                        return False, "Pairing cancelled."
                    pairing.pin(pin)
                else:
                    pairing.pin(1234)
                await pairing.finish()
                if not pairing.has_paired:
                    return False, f"{protocol.name} pairing failed."
                paired_any = True
            finally:
                await pairing.close()

        await self._storage.save()
        self.speakers[identifier] = Speaker.from_config(conf)
        return True, "Paired successfully." if paired_any else "Pairing was not required."

    # -- capture ------------------------------------------------------------

    def set_audio_device(self, device: LoopbackDevice) -> None:
        self._submit(self._set_audio_device(device)).result(30)

    async def _set_audio_device(self, device: LoopbackDevice) -> None:
        if self._audio_device and self._audio_device.index == device.index:
            return
        self._audio_device = device
        # Restart live sessions so they pick up the new capture.
        targets = [(s.identifier, s.address, s.name) for s in self._sessions.values()]
        await self._stop_all()
        for identifier, address, name in targets:
            await self._start_session(identifier, address, name)

    def _ensure_capture(self) -> LoopbackCapture:
        if self._capture is None:
            if self._audio_device is None:
                raise RuntimeError("No audio capture device selected")
            self._capture = LoopbackCapture(self._audio_device)
        return self._capture

    def _release_capture_if_idle(self) -> None:
        if self._capture is not None and self._capture.sink_count == 0:
            self._capture.stop()
            self._capture = None

    # -- sessions -----------------------------------------------------------

    def start_session(self, identifier: str, address: Optional[str], name: str) -> None:
        self._submit(self._start_session(identifier, address, name)).result(10)

    async def _start_session(self, identifier: str, address: Optional[str], name: str) -> None:
        existing = self._sessions.get(identifier)
        if existing is not None and existing.task and not existing.task.done():
            return
        session = _Session(identifier, address, name)
        self._sessions[identifier] = session
        session.task = self.loop.create_task(self._run_session(session))

    async def _run_session(self, session: _Session) -> None:
        backoff = 2
        try:
            while not session.stop_requested:
                try:
                    self._set_state(session, State.CONNECTING, "Looking for speaker…")
                    conf = await self._find_config(session.identifier, session.address)
                    if conf is None:
                        raise ConnectionError("Speaker not found on the network")
                    session.name = conf.name
                    session.address = str(conf.address)
                    self.speakers[session.identifier] = Speaker.from_config(conf)

                    self._set_state(session, State.CONNECTING, f"Connecting to {conf.name}…")
                    session.atv = await pyatv.connect(conf, self.loop, storage=self._storage)

                    capture = self._ensure_capture()
                    session.sink = await self.loop.run_in_executor(None, capture.open_sink)

                    metadata = MediaMetadata(
                        title=f"{socket.gethostname()} desktop audio",
                        artist=APP_NAME,
                        album=capture.device.display_name,
                    )
                    self._set_state(session, State.STREAMING, conf.name)
                    backoff = 2
                    try:
                        await session.atv.audio.set_volume(self._volume_for(session.identifier))
                    except Exception:  # noqa: BLE001
                        _LOGGER.debug("Initial volume set deferred", exc_info=True)

                    await session.atv.stream.stream_file(session.sink, metadata=metadata)
                    # Returns when the (~6 h) WAV size is exhausted; just reconnect.
                    _LOGGER.info("[%s] stream ended, restarting", session.name)
                except asyncio.CancelledError:
                    raise
                except Exception as ex:  # noqa: BLE001
                    if session.stop_requested:
                        break
                    _LOGGER.exception("[%s] streaming failed", session.name)
                    await self._teardown(session)
                    self._set_state(
                        session, State.ERROR, f"{friendly_error(ex)} – retry in {backoff}s"
                    )
                    await asyncio.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                    continue
                await self._teardown(session)
        finally:
            await self._teardown(session)
            self._sessions.pop(session.identifier, None)
            self._set_state(session, State.IDLE)

    async def _teardown(self, session: _Session) -> None:
        sink, session.sink = session.sink, None
        if sink is not None and self._capture is not None:
            await self.loop.run_in_executor(None, self._capture.close_sink, sink)
        atv, session.atv = session.atv, None
        if atv is not None:
            try:
                atv.close()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error closing device", exc_info=True)
        self._release_capture_if_idle()

    def stop_session(self, identifier: str, timeout: float = 10.0) -> None:
        try:
            self._submit(self._stop_session(identifier)).result(timeout)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Stop session failed")

    async def _stop_session(self, identifier: str) -> None:
        session = self._sessions.get(identifier)
        if session is None:
            return
        session.stop_requested = True
        if session.sink is not None:
            session.sink.close()  # unblocks decoder thread waiting in read()
        task = session.task
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(task, 8)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Session task ended with error", exc_info=True)

    def stop_all(self, timeout: float = 15.0) -> None:
        try:
            self._submit(self._stop_all()).result(timeout)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Stop all failed")

    async def _stop_all(self) -> None:
        for identifier in list(self._sessions):
            await self._stop_session(identifier)
        self._release_capture_if_idle()

    def session_state(self, identifier: str) -> tuple[str, str]:
        session = self._sessions.get(identifier)
        return (session.state, session.detail) if session else (State.IDLE, "")

    @property
    def active_sessions(self) -> list[str]:
        return [i for i, s in self._sessions.items() if s.task and not s.task.done()]

    @property
    def overall_state(self) -> str:
        states = {s.state for s in self._sessions.values()}
        if State.STREAMING in states:
            return State.STREAMING
        if State.CONNECTING in states:
            return State.CONNECTING
        if State.ERROR in states:
            return State.ERROR
        return State.IDLE

    # -- volume -------------------------------------------------------------

    def _volume_for(self, identifier: str) -> float:
        return self._volumes.get(identifier, self._volume)

    def set_volume(self, level: float, identifier: Optional[str] = None) -> None:
        """Set one speaker's level, or (identifier=None) the master level for all."""
        level = max(0.0, min(100.0, level))
        if identifier is None:
            self._volume = level
            self._volumes.clear()
        else:
            self._volumes[identifier] = level
        self.loop.call_soon_threadsafe(lambda: self.loop.create_task(self._apply_volume(identifier)))

    async def _apply_volume(self, identifier: Optional[str]) -> None:
        for session in list(self._sessions.values()):
            if session.atv is None or (identifier and session.identifier != identifier):
                continue
            try:
                await session.atv.audio.set_volume(self._volume_for(session.identifier))
            except Exception:  # noqa: BLE001
                _LOGGER.warning("[%s] failed to set volume", session.name, exc_info=True)


def friendly_error(ex: Exception) -> str:
    if isinstance(ex, pyexc.AuthenticationError):
        return "Authentication failed (check password / pairing)"
    if isinstance(ex, pyexc.PairingError):
        return "Pairing required"
    if isinstance(ex, pyexc.NotSupportedError):
        return "Speaker does not support streaming"
    if isinstance(ex, (ConnectionError, OSError, asyncio.TimeoutError, pyexc.ConnectionFailedError)):
        return str(ex) or "Connection failed"
    return f"{type(ex).__name__}: {ex}" if str(ex) else type(ex).__name__
