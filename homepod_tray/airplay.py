"""AirPlay (pyatv) worker running its own asyncio loop on a background thread.

Behaves like an iPhone picking a HomePod from the AirPlay sheet: discovery is
mDNS-only and limited to HomePods, and the first connection to a speaker pairs
automatically – the HomePod reads a 4-digit code aloud, the user types it in, and
the credentials are stored so later connections are silent.

Supports any number of simultaneous speaker sessions sharing one desktop capture.
Each session reconnects independently with exponential backoff.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Callable, Optional

import pyatv
from pyatv import exceptions as pyexc
from pyatv.const import DeviceModel, PairingRequirement, Protocol
from pyatv.interface import BaseConfig, MediaMetadata

from . import APP_NAME
from .capture import LiveWavStream, LoopbackCapture, LoopbackDevice
from .storage import ProtectedFileStorage

_LOGGER = logging.getLogger(__name__)

STREAM_PROTOCOLS = {Protocol.RAOP, Protocol.AirPlay}
HOMEPOD_MODELS = {DeviceModel.HomePod, DeviceModel.HomePodMini}

ACCESS_HELP = (
    "Open the Home app, long-press the HomePod, choose Settings and set "
    "'Allow Speaker & TV Access' to 'Everyone' or 'Anyone on the Same Network'."
)


class SetupAborted(Exception):
    """Pairing / password entry was cancelled or is impossible – do not retry."""


@dataclass(frozen=True)
class Speaker:
    """What the app keeps about a HomePod: its mDNS identity, name and model – never its IP."""

    identifier: str
    name: str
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
    def __init__(self, identifier: str, name: str) -> None:
        self.identifier = identifier
        self.name = name
        self.task: Optional[asyncio.Task] = None
        self.atv = None
        self.sink: Optional[LiveWavStream] = None
        self.state = State.IDLE
        self.detail = ""
        self.stop_requested = False
        self.auth_failures = 0


StateCallback = Callable[[str, str, str], None]  # identifier, state, detail
Prompt = Callable[[str], Optional[str]]  # prompt text -> user input (None = cancelled)


class AirPlayWorker:
    """Thread-safe facade over pyatv. All public methods may be called from any thread."""

    def __init__(
        self,
        storage_path: str,
        on_state: StateCallback,
        ask_pin: Prompt,
        ask_password: Prompt,
        client_name: Optional[str] = None,
        homepod_only: bool = True,
    ) -> None:
        self._storage_path = storage_path
        self._on_state = on_state
        self._ask_pin = ask_pin
        self._ask_password = ask_password
        self._client_name = (client_name or APP_NAME)[:32]
        self._homepod_only = homepod_only
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name="airplay-loop", daemon=True)
        self._storage: Optional[ProtectedFileStorage] = None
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
        self._storage = ProtectedFileStorage(self._storage_path, self.loop)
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

    def scan(self, timeout: int = 5) -> list[Speaker]:
        return self._submit(self._scan(timeout)).result(timeout + 15)

    async def _scan(self, timeout: int) -> list[Speaker]:
        confs = await pyatv.scan(
            self.loop,
            timeout=timeout,
            protocol=STREAM_PROTOCOLS,
            storage=self._storage,
        )
        found = []
        for conf in confs:
            if conf.get_service(Protocol.RAOP) is None:
                continue
            speaker = Speaker.from_config(conf)
            if self._homepod_only and not speaker.is_homepod:
                continue
            self.speakers[speaker.identifier] = speaker
            found.append(speaker)
        found.sort(key=lambda s: (not s.is_homepod, s.name.lower()))
        _LOGGER.info("Scan found %d HomePod(s): %s", len(found), [s.name for s in found])
        return found

    async def _find_config(self, identifier: str, timeout: int = 5) -> Optional[BaseConfig]:
        # Like iOS: the speaker is re-discovered by its mDNS identity every time,
        # so no network addresses ever need to be remembered.
        confs = await pyatv.scan(
            self.loop, timeout=timeout, identifier=identifier, storage=self._storage
        )
        conf = confs[0] if confs else None
        if conf is not None:
            await self._apply_identity(conf)
        return conf

    async def _apply_identity(self, conf: BaseConfig) -> None:
        """Present ourselves to the HomePod like an iPhone would.

        pyatv already advertises an iPhone model / iOS version; only the friendly
        name (shown by the HomePod and the Home app) defaults to 'pyatv'. The app
        name is used rather than the PC's hostname so nothing about this machine
        is disclosed.
        """
        settings = await self._storage.get_settings(conf)
        if settings.info.name != self._client_name:
            settings.info.name = self._client_name
            conf.apply(settings)
            await self._storage.save()

    # -- credentials --------------------------------------------------------

    @staticmethod
    def _stream_services(conf: BaseConfig):
        return [s for s in (conf.get_service(p) for p in (Protocol.AirPlay, Protocol.RAOP)) if s]

    async def _clear_credentials(self, conf: BaseConfig) -> None:
        settings = await self._storage.get_settings(conf)
        for proto in (settings.protocols.airplay, settings.protocols.raop):
            proto.credentials = None
            proto.password = None
        for service in self._stream_services(conf):
            service.credentials = None
            service.password = None
        await self._storage.save()

    async def _ensure_access(self, conf: BaseConfig, on_progress: Callable[[str], None]) -> bool:
        """Pair and/or collect the AirPlay password if the speaker demands it.

        Mirrors what an iPhone does on first use: the HomePod reads a code aloud,
        the user types it once and it is never asked again. Returns True when
        something new was stored. Raises SetupAborted if the user cancels or the
        HomePod refuses third-party access.
        """
        changed = False
        for service in self._stream_services(conf):
            if service.pairing == PairingRequirement.Disabled:
                raise SetupAborted(f"{conf.name} only allows people sharing its Home.\n\n{ACCESS_HELP}")
            if service.pairing != PairingRequirement.Mandatory or service.credentials:
                continue

            on_progress(f"Pairing with {conf.name} – listen for the code…")
            pairing = await pyatv.pair(conf, service.protocol, self.loop, storage=self._storage)
            try:
                await pairing.begin()
                if pairing.device_provides_pin:
                    pin = await self.loop.run_in_executor(
                        None,
                        self._ask_pin,
                        f"{conf.name} is reading a 4-digit code aloud.\nEnter it to finish pairing:",
                    )
                    if not pin or not pin.strip():
                        raise SetupAborted("Pairing cancelled.")
                    pairing.pin(pin.strip())
                else:
                    pairing.pin(1234)
                await pairing.finish()
                if not pairing.has_paired:
                    raise pyexc.PairingError(f"{conf.name} rejected the code.")
            finally:
                await pairing.close()
            changed = True

        if any(s.requires_password and not s.password for s in self._stream_services(conf)):
            on_progress(f"{conf.name} asks for its AirPlay password…")
            password = await self.loop.run_in_executor(
                None, self._ask_password, f"Enter the AirPlay password set for {conf.name} in the Home app:"
            )
            if password is None or not password:
                raise SetupAborted("Password entry cancelled.")
            settings = await self._storage.get_settings(conf)
            settings.protocols.raop.password = password
            settings.protocols.airplay.password = password
            conf.apply(settings)
            changed = True

        if changed:
            await self._storage.save()
            self.speakers[str(conf.identifier)] = Speaker.from_config(conf)
        return changed

    def repair(self, identifier: str) -> tuple[bool, str]:
        """Throw away stored credentials and run the first-time setup again."""
        return self._submit(self._repair(identifier)).result(300)

    async def _repair(self, identifier: str) -> tuple[bool, str]:
        await self._stop_session(identifier)
        conf = await self._find_config(identifier)
        if conf is None:
            return False, "HomePod not found on the network."
        await self._clear_credentials(conf)
        try:
            changed = await self._ensure_access(conf, lambda _msg: None)
        except SetupAborted as ex:
            return False, str(ex)
        except Exception as ex:  # noqa: BLE001
            _LOGGER.exception("Re-pairing %s failed", conf.name)
            return False, friendly_error(ex)
        return True, "Paired – ready to play." if changed else f"{conf.name} does not need pairing."

    def forget(self, identifier: str) -> None:
        """Stop streaming and drop stored credentials for a speaker (works offline)."""
        try:
            self._submit(self._forget(identifier)).result(20)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Forget failed")

    async def _forget(self, identifier: str) -> None:
        await self._stop_session(identifier)
        self.speakers.pop(identifier, None)
        stale = [
            s for s in self._storage.settings
            if identifier in (s.protocols.airplay.identifier, s.protocols.raop.identifier)
        ]
        for settings in stale:
            await self._storage.remove_settings(settings)
        if stale:
            await self._storage.save()

    # -- capture ------------------------------------------------------------

    def set_audio_device(self, device: LoopbackDevice) -> None:
        self._submit(self._set_audio_device(device)).result(30)

    async def _set_audio_device(self, device: LoopbackDevice) -> None:
        if self._audio_device and self._audio_device.index == device.index:
            return
        self._audio_device = device
        # Restart live sessions so they pick up the new capture.
        targets = [(s.identifier, s.name) for s in self._sessions.values()]
        await self._stop_all()
        for identifier, name in targets:
            await self._start_session(identifier, name)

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

    def start_session(self, identifier: str, name: str) -> None:
        self._submit(self._start_session(identifier, name)).result(10)

    async def _start_session(self, identifier: str, name: str) -> None:
        existing = self._sessions.get(identifier)
        if existing is not None and existing.task and not existing.task.done():
            return
        session = _Session(identifier, name)
        self._sessions[identifier] = session
        session.task = self.loop.create_task(self._run_session(session))

    async def _run_session(self, session: _Session) -> None:
        backoff = 2
        try:
            while not session.stop_requested:
                conf: Optional[BaseConfig] = None
                try:
                    self._set_state(session, State.CONNECTING, "Looking for HomePod…")
                    conf = await self._find_config(session.identifier)
                    if conf is None:
                        raise ConnectionError("HomePod not found on the network")
                    session.name = conf.name
                    self.speakers[session.identifier] = Speaker.from_config(conf)

                    await self._ensure_access(
                        conf, lambda msg: self._set_state(session, State.CONNECTING, msg)
                    )

                    self._set_state(session, State.CONNECTING, f"Connecting to {conf.name}…")
                    session.atv = await pyatv.connect(conf, self.loop, storage=self._storage)

                    capture = self._ensure_capture()
                    session.sink = await self.loop.run_in_executor(None, capture.open_sink)

                    metadata = MediaMetadata(title="Desktop audio", artist=APP_NAME)
                    self._set_state(session, State.STREAMING, conf.name)
                    backoff = 2
                    session.auth_failures = 0
                    try:
                        await session.atv.audio.set_volume(self._volume_for(session.identifier))
                    except Exception:  # noqa: BLE001
                        _LOGGER.debug("Initial volume set deferred", exc_info=True)

                    await session.atv.stream.stream_file(session.sink, metadata=metadata)
                    # Returns when the (~6 h) WAV size is exhausted; just reconnect.
                    _LOGGER.info("[%s] stream ended, restarting", session.name)
                except asyncio.CancelledError:
                    raise
                except SetupAborted as ex:
                    await self._teardown(session)
                    session.stop_requested = True
                    self._set_state(session, State.ERROR, str(ex))
                    break
                except Exception as ex:  # noqa: BLE001
                    if session.stop_requested:
                        break
                    _LOGGER.exception("[%s] streaming failed", session.name)
                    await self._teardown(session)
                    if isinstance(ex, AUTH_ERRORS):
                        session.auth_failures += 1
                        if session.auth_failures <= 1 and conf is not None:
                            # Stale credentials (e.g. HomePod was reset): pair again right away.
                            await self._clear_credentials(conf)
                            self._set_state(session, State.CONNECTING, "Credentials rejected – pairing again…")
                            continue
                        session.stop_requested = True
                        self._set_state(session, State.ERROR, friendly_error(ex))
                        break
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
            for attempt in range(2):
                try:
                    await session.atv.audio.set_volume(self._volume_for(session.identifier))
                    break
                except Exception:  # noqa: BLE001
                    if attempt == 0 and session.atv is not None:
                        await asyncio.sleep(1.5)  # stream not yet in a state that accepts SET_PARAMETER
                        continue
                    _LOGGER.warning("[%s] failed to set volume", session.name, exc_info=True)


AUTH_ERRORS = (
    pyexc.AuthenticationError,
    pyexc.InvalidCredentialsError,
    pyexc.NoCredentialsError,
)


def friendly_error(ex: Exception) -> str:
    if isinstance(ex, AUTH_ERRORS):
        return "HomePod rejected the pairing – use Re-pair… and enter the spoken code again"
    if isinstance(ex, pyexc.PairingError):
        return str(ex) or "Pairing failed"
    if isinstance(ex, pyexc.NotSupportedError):
        return "Speaker does not support streaming"
    if isinstance(ex, (ConnectionError, OSError, asyncio.TimeoutError, pyexc.ConnectionFailedError)):
        return str(ex) or "Connection failed"
    return f"{type(ex).__name__}: {ex}" if str(ex) else type(ex).__name__
