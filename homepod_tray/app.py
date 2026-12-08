"""System tray UI (pystray) tying together config, capture and the AirPlay worker."""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import webbrowser
from logging.handlers import RotatingFileHandler
from typing import Optional

import pystray
from pystray import Menu, MenuItem as Item

from . import APP_NAME, __version__
from . import autostart, dialogs, ui
from .airplay import AirPlayWorker, Speaker, State
from .capture import LoopbackDevice, find_device, list_loopback_devices
from .config import Config, data_dir, is_installed
from .icons import speaker_icon

_LOGGER = logging.getLogger(__name__)

MULTIROOM_NOTE = (
    "Multi-room here streams to each speaker independently. HomePod stereo pairs "
    "(set up in the Home app) appear as ONE speaker and stay perfectly in sync.\n\n"
    "Separate speakers/pairs may drift by a fraction of a second relative to each "
    "other because Apple's clock-sync protocol is not available to third-party "
    "senders."
)


APP_USER_MODEL_ID = f"{APP_NAME}.Tray"

_NIIF_USER = 0x00000004
_NIIF_LARGE_ICON = 0x00000020
_NIIF_RESPECT_QUIET_TIME = 0x00000080


class BrandedIcon(pystray.Icon):
    """pystray icon whose toasts use the tray icon instead of the generic info glyph."""

    def _notify(self, message, title=None):
        from pystray._util import win32

        self._assert_icon_handle()
        self._message(
            win32.NIM_MODIFY,
            win32.NIF_INFO,
            szInfo=message,
            szInfoTitle=title or self.title or "",
            dwInfoFlags=_NIIF_USER | _NIIF_LARGE_ICON | _NIIF_RESPECT_QUIET_TIME,
            hBalloonIcon=self._icon_handle,
        )


def register_app_identity() -> None:
    """Make Windows attribute toasts to HomePodTray (name + icon) rather than python.exe."""
    import ctypes
    import winreg

    from .icons import icon_sizes

    icon_path = data_dir() / f"{APP_NAME}.ico"
    try:
        if not icon_path.exists():
            images = icon_sizes()
            images[-1].save(icon_path, format="ICO", sizes=[im.size for im in images], append_images=images[:-1])
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{APP_USER_MODEL_ID}"
        ) as key:
            winreg.SetValueEx(key, "DisplayName", 0, winreg.REG_SZ, APP_NAME)
            winreg.SetValueEx(key, "IconUri", 0, winreg.REG_SZ, str(icon_path))
            winreg.SetValueEx(key, "IconBackgroundColor", 0, winreg.REG_SZ, "0")
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:  # noqa: BLE001
        _LOGGER.warning("Could not register app identity for notifications", exc_info=True)


def setup_logging() -> str:
    log_path = data_dir() / f"{APP_NAME}.log"
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    try:
        handler = RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=2, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        root.addHandler(handler)
    except OSError:
        root.addHandler(logging.NullHandler())
    logging.getLogger("pyatv").setLevel(logging.INFO)
    logging.getLogger("zeroconf").setLevel(logging.WARNING)
    return str(log_path)


class TrayApp:
    def __init__(self) -> None:
        self.config = Config()
        self.log_path = setup_logging()
        register_app_identity()
        _LOGGER.info("%s %s starting (data dir: %s, installed=%s)", APP_NAME, __version__, data_dir(), is_installed())

        self.worker = AirPlayWorker(
            storage_path=str(data_dir() / "pyatv.conf"),
            on_state=self._on_state,
            ask_pin=lambda prompt: dialogs.ask_text("Pair speaker", prompt),
        )
        self.audio_devices: list[LoopbackDevice] = []
        self.audio_device: Optional[LoopbackDevice] = None
        self.nearby: list[Speaker] = []
        self._busy = False
        self._icons = {s: speaker_icon(s) for s in ("idle", "connecting", "streaming", "error")}
        self.icon = BrandedIcon(APP_NAME, self._icons["idle"], APP_NAME, menu=Menu(self._build_menu))
        self.ui = ui.UIThread.get()
        self.panel = ui.Panel(self.ui, self)

    # -- lifecycle ----------------------------------------------------------

    def run(self) -> None:
        self.worker.start()
        self._refresh_audio_devices()
        self.worker.set_volume(float(self.config.get("volume")))
        for identifier, info in self.config.speakers.items():
            if "volume" in info:
                self.worker.set_volume(float(info["volume"]), identifier)
        if self.audio_device:
            self.worker.set_audio_device(self.audio_device)
        self.icon.run(setup=self._on_ready)

    def _on_ready(self, icon: pystray.Icon) -> None:
        icon.visible = True
        if self.config.get("autoconnect") and self.config.active:
            self._run_bg(self._start_active)
        elif not self.config.speakers:
            icon.notify("Click the icon, then 'Scan for speakers' to find your HomePod.", APP_NAME)

    def quit(self) -> None:
        _LOGGER.info("Quitting")
        try:
            self.worker.shutdown()
        finally:
            self.icon.stop()
            self.ui.stop()

    def _run_bg(self, fn, *args) -> None:
        threading.Thread(target=self._guard, args=(fn, *args), daemon=True).start()

    def _guard(self, fn, *args) -> None:
        try:
            fn(*args)
        except Exception as ex:  # noqa: BLE001
            _LOGGER.exception("Operation failed")
            dialogs.show_error(APP_NAME, f"{type(ex).__name__}: {ex}")
        finally:
            self.icon.update_menu()
            self.panel.refresh()

    # -- state ------------------------------------------------------------

    def _on_state(self, identifier: str, state: str, detail: str) -> None:
        _LOGGER.info("[%s] %s %s", self._speaker_name(identifier), state, detail)
        overall = self.worker.overall_state
        self.icon.icon = self._icons[overall]
        names = [self.config.speakers.get(i, {}).get("name", i) for i in self.worker.active_sessions]
        if overall == State.STREAMING:
            title = f"{APP_NAME} – streaming to {', '.join(names)}"
        elif overall == State.CONNECTING:
            title = f"{APP_NAME} – {detail or 'connecting…'}"
        elif overall == State.ERROR:
            title = f"{APP_NAME} – {detail}"
        else:
            title = f"{APP_NAME} – idle"
        self.icon.title = title[:127]
        if state == State.ERROR and "retry in 2s" in detail:
            name = self.config.speakers.get(identifier, {}).get("name", identifier)
            self.icon.notify(detail, f"{name}")
        self.icon.update_menu()
        self.panel.refresh()

    # -- speakers ---------------------------------------------------------

    def _speaker_name(self, identifier: str) -> str:
        return self.config.speakers.get(identifier, {}).get("name", identifier)

    def everywhere_on(self) -> bool:
        speakers = self.config.speakers
        return bool(speakers) and set(self.config.active) == set(speakers)

    def _set_everywhere(self, enabled: bool) -> None:
        """Play on every saved speaker at once (or stop all of them)."""
        if enabled:
            if not self.audio_device:
                dialogs.show_error(APP_NAME, "No audio output device found to capture.")
                return
            self.config.set_active(list(self.config.speakers))
            for identifier, info in self.config.speakers.items():
                self.worker.start_session(identifier, info.get("address"), info["name"])
        else:
            self.config.set_active([])
            self.worker.stop_all()

    def _start_active(self) -> None:
        if not self.audio_device:
            dialogs.show_error(APP_NAME, "No audio output device found to capture.")
            return
        for identifier in self.config.active:
            info = self.config.speakers[identifier]
            self.worker.start_session(identifier, info.get("address"), info["name"])

    def _toggle_speaker(self, identifier: str) -> None:
        active = self.config.active
        if identifier in active:
            active.remove(identifier)
            self.config.set_active(active)
            self._run_bg(self.worker.stop_session, identifier)
        else:
            active.append(identifier)
            self.config.set_active(active)
            if len(active) == 2:
                self.icon.notify(MULTIROOM_NOTE[:255], "Multi-room")
            info = self.config.speakers[identifier]
            if not self.audio_device:
                dialogs.show_error(APP_NAME, "No audio output device found to capture.")
                return
            self._run_bg(self.worker.start_session, identifier, info.get("address"), info["name"])

    def _stop_all(self) -> None:
        self._run_bg(self.worker.stop_all)

    def _scan(self) -> None:
        if self._busy:
            return
        self._busy = True
        try:
            self.nearby = self.worker.scan(timeout=5)
            if not self.nearby:
                dialogs.show_info(
                    APP_NAME,
                    "No AirPlay speakers found.\n\nMake sure the HomePod is on the same "
                    "Wi-Fi/LAN and that mDNS (UDP 5353) is not blocked by your firewall.",
                )
            else:
                self.icon.notify(
                    "Found: " + ", ".join(s.name for s in self.nearby[:6]) + "\nOpen 'Nearby speakers' to save one.",
                    APP_NAME,
                )
        finally:
            self._busy = False

    def _save_nearby(self, speaker: Speaker) -> None:
        self.config.save_speaker(speaker.identifier, speaker.name, speaker.address, speaker.model)
        self.nearby = [s for s in self.nearby if s.identifier != speaker.identifier]
        if speaker.needs_pairing:
            if dialogs.ask_yes_no(
                APP_NAME, f"{speaker.name} requires pairing before it can be used. Pair now?"
            ):
                self._run_bg(self._pair, speaker.identifier)
        elif speaker.needs_password:
            self._run_bg(self._set_password, speaker.identifier)

    def _pair(self, identifier: str) -> None:
        info = self.config.speakers.get(identifier, {})
        ok, message = self.worker.pair(identifier, info.get("address"))
        (dialogs.show_info if ok else dialogs.show_error)(f"Pair {info.get('name', '')}", message)

    def _set_password(self, identifier: str) -> None:
        info = self.config.speakers.get(identifier, {})
        pw = dialogs.ask_text(
            f"Password for {info.get('name', '')}",
            "Enter the AirPlay password (leave empty to clear):",
            secret=True,
        )
        if pw is None:
            return
        if self.worker.set_password(identifier, info.get("address"), pw):
            dialogs.show_info(APP_NAME, "Password saved.")
        else:
            dialogs.show_error(APP_NAME, "Speaker not found on the network.")

    def _forget(self, identifier: str) -> None:
        name = self._speaker_name(identifier)
        if dialogs.ask_yes_no(APP_NAME, f"Forget {name}?"):
            self.worker.stop_session(identifier)
            self.config.forget_speaker(identifier)

    def _add_by_ip(self) -> None:
        ip = dialogs.ask_text(APP_NAME, "Speaker IP address:")
        if not ip:
            return
        found = self.worker.scan(timeout=3, hosts=[ip.strip()])
        if not found:
            dialogs.show_error(APP_NAME, f"No AirPlay speaker answered at {ip}.")
            return
        self.nearby = found

    # -- audio / volume ---------------------------------------------------

    def _refresh_audio_devices(self) -> None:
        self.audio_devices = list_loopback_devices()
        self.audio_device = find_device(self.config.get("audio_device"))

    def _select_audio(self, device: LoopbackDevice) -> None:
        self.config.set("audio_device", device.name)
        self.audio_device = device
        self._run_bg(self.worker.set_audio_device, device)

    def _set_volume(self, level: int, identifier: Optional[str] = None) -> None:
        level = max(0, min(100, level))
        if identifier is None:
            self.config.set_master_volume(level)
        else:
            self.config.set_speaker_volume(identifier, level)
        self.worker.set_volume(float(level), identifier)

    # -- misc helpers used by the panel ------------------------------------

    def _autostart_enabled(self) -> bool:
        return autostart.is_enabled()

    def _set_autostart(self, enabled: bool) -> None:
        if not autostart.set_enabled(enabled):
            dialogs.show_error(APP_NAME, "Could not update the Windows startup entry.")

    def _open_data_folder(self) -> None:
        os.startfile(str(data_dir()))

    def _open_log(self) -> None:
        os.startfile(self.log_path)

    # -- menu -------------------------------------------------------------

    def _build_menu(self):
        overall = self.worker.overall_state
        active = self.config.active
        if overall == State.STREAMING:
            status = "● Streaming to " + ", ".join(self._speaker_name(i) for i in self.worker.active_sessions)
        elif overall == State.CONNECTING:
            status = "◌ Connecting…"
        elif overall == State.ERROR:
            status = "✖ " + next((d for _, (s, d) in ((i, self.worker.session_state(i)) for i in active) if s == State.ERROR), "Error")
        else:
            status = "○ Idle"

        yield Item("Open panel", lambda: self.panel.toggle(), default=True, visible=False)
        yield Item(status[:60], None, enabled=False)
        yield Menu.SEPARATOR
        yield Item("Saved speakers", Menu(self._saved_menu))
        yield Item("Nearby speakers", Menu(self._nearby_menu))
        yield Item(
            "Play everywhere (all saved speakers)",
            lambda: self._run_bg(self._set_everywhere, True),
            enabled=len(self.config.speakers) > 1 and not self.everywhere_on(),
        )
        yield Item(
            "Stop streaming",
            lambda: self._stop_all(),
            enabled=bool(self.worker.active_sessions),
        )
        yield Item(
            "Start streaming to selected",
            lambda: self._run_bg(self._start_active),
            enabled=bool(active) and not self.worker.active_sessions,
        )
        yield Menu.SEPARATOR
        yield Item("Volume (master)", Menu(self._volume_menu))
        yield Item("Audio source", Menu(self._audio_menu))
        yield Menu.SEPARATOR
        yield Item(
            "Connect on launch",
            lambda: self.config.set("autoconnect", not self.config.get("autoconnect")),
            checked=lambda _: bool(self.config.get("autoconnect")),
        )
        yield Item(
            "Start with Windows",
            lambda: autostart.set_enabled(not autostart.is_enabled()),
            checked=lambda _: autostart.is_enabled(),
        )
        yield Menu.SEPARATOR
        yield Item("Open data folder", lambda: self._open_data_folder())
        yield Item("View log", lambda: self._open_log())
        yield Item("About multi-room / HomePod sync", lambda: dialogs.show_info("Multi-room", MULTIROOM_NOTE))
        yield Item(f"{APP_NAME} v{__version__}", None, enabled=False)
        yield Item("Quit", lambda: self.quit())

    def _saved_menu(self):
        speakers = self.config.speakers
        if not speakers:
            yield Item("(none saved – use Nearby speakers)", None, enabled=False)
            return
        active = self.config.active
        for identifier, info in sorted(speakers.items(), key=lambda kv: kv[1]["name"].lower()):
            state, detail = self.worker.session_state(identifier)
            marker = {"streaming": " ●", "connecting": " ◌", "error": " ✖"}.get(state, "")
            yield Item(
                f"{info['name']}{marker}",
                Menu(
                    Item(
                        "Play here",
                        (lambda i: lambda: self._toggle_speaker(i))(identifier),
                        checked=(lambda i: lambda _: i in self.config.active)(identifier),
                    ),
                    Item(detail[:50] if detail else info.get("model", ""), None, enabled=False),
                    Menu.SEPARATOR,
                    Item("Pair…", (lambda i: lambda: self._run_bg(self._pair, i))(identifier)),
                    Item("Set password…", (lambda i: lambda: self._run_bg(self._set_password, i))(identifier)),
                    Item("Forget", (lambda i: lambda: self._run_bg(self._forget, i))(identifier)),
                ),
            )
        if len(speakers) > 1:
            yield Menu.SEPARATOR
            yield Item(f"{len(active)} selected – click 'Play here' to add/remove", None, enabled=False)

    def _nearby_menu(self):
        yield Item("Scan now" + (" (scanning…)" if self._busy else ""), lambda: self._run_bg(self._scan), enabled=not self._busy)
        yield Item("Add by IP address…", lambda: self._run_bg(self._add_by_ip))
        unsaved = [s for s in self.nearby if s.identifier not in self.config.speakers]
        if unsaved:
            yield Menu.SEPARATOR
            for sp in unsaved:
                tag = " (HomePod)" if sp.is_homepod else f" ({sp.model})"
                yield Item(
                    f"Save {sp.name}{tag}",
                    (lambda s: lambda: self._run_bg(self._save_nearby, s))(sp),
                )
        elif self.nearby:
            yield Menu.SEPARATOR
            yield Item("All nearby speakers already saved", None, enabled=False)

    def _volume_menu(self):
        current = int(self.config.get("volume"))
        yield Item("Louder (+5)", lambda: self._set_volume(current + 5))
        yield Item("Quieter (−5)", lambda: self._set_volume(current - 5))
        yield Menu.SEPARATOR
        for level in range(100, -1, -10):
            yield Item(
                f"{level}%",
                (lambda lv: lambda: self._set_volume(lv))(level),
                checked=(lambda lv: lambda _: int(self.config.get("volume")) == lv)(level),
                radio=True,
            )

    def _audio_menu(self):
        yield Item("Refresh devices", lambda: self._refresh_audio_devices())
        yield Menu.SEPARATOR
        for dev in self.audio_devices:
            label = dev.display_name + (" (default)" if dev.is_default else "")
            yield Item(
                label,
                (lambda d: lambda: self._select_audio(d))(dev),
                checked=(lambda d: lambda _: self.audio_device is not None and self.audio_device.index == d.index)(dev),
                radio=True,
            )


def main() -> None:
    import ctypes

    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # crisp UI on high-DPI displays
    except Exception:  # noqa: BLE001
        pass

    # Single instance guard
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, f"Local\\{APP_NAME}-instance")
    if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        dialogs.show_info(APP_NAME, f"{APP_NAME} is already running in the system tray.")
        return
    try:
        TrayApp().run()
    except Exception as ex:  # noqa: BLE001
        _LOGGER.exception("Fatal error")
        dialogs.show_error(APP_NAME, f"{APP_NAME} could not start:\n\n{type(ex).__name__}: {ex}")
    finally:
        ctypes.windll.kernel32.CloseHandle(mutex)
