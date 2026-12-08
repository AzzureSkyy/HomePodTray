# HomePodTray

Stream your Windows desktop audio to one or more HomePods (or any AirPlay speaker)
from a small system-tray app. No Apple software needed.

## Three ways to run

| | Portable exe | Portable folder | Installer |
|---|---|---|---|
| File | `HomePodTray.exe` | `HomePodTray-portable-1.0.0.zip` | `HomePodTray-Setup-1.0.0.exe` |
| Install | none – run it from any folder / USB stick | none – unzip anywhere, run `HomePodTray.exe` | choose a directory, Start-menu + optional desktop shortcut |
| Settings & credentials | stored **next to the exe** (`HomePodTray.json`, `pyatv.conf`, `HomePodTray.log`) | same, next to the exe | stored in `%LOCALAPPDATA%\HomePodTray` |
| Uninstall | delete the file | delete the folder | *Uninstall HomePodTray* in Settings → Apps (also removes `%LOCALAPPDATA%\HomePodTray` and the autostart entry) |

The single exe unpacks itself to `%TEMP%` on every launch; if your antivirus ever interrupts that
("Failed to import encodings module" / "failed to start embedded python interpreter"), simply
launch it again, or use the portable folder / installer, which need no unpacking step.

All builds have a **Start with Windows** switch in the panel and tray menu.

## First run

1. **Left-click** the tray icon to open the control panel, then **Scan for speakers**.
2. Press **Save** next to each HomePod you want to remember (you only do this once per speaker).
3. Flip a speaker's switch to start streaming to it. Flip several to play on more than one
   speaker at once, or use the **Everywhere** switch to play on all saved speakers.
4. The **Master volume** knob sets every speaker's level; each speaker card also has its own
   small knob for a per-speaker offset (drag up/down, scroll, double-click to reset to 50 %).
   Windows volume still applies on top.

If a HomePod asks for pairing / password:

* Home app → long-press the speaker → *Settings* → **Allow Speaker & TV Access** →
  *Everyone* or *Anyone on the Same Network*. With *Require Password* on, use
  **Set password…** in the speaker's ⋯ menu.

## Control panel (left-click)

A dark, macOS-style popover near the tray with:

* **Speakers** – one card per saved speaker: status dot, model, ⋯ menu (Pair / Set password / Forget),
  volume knob and on/off switch. **Everywhere** switch appears once you have two or more.
* **Nearby** – scan results with a *Save* button; **Scan for speakers** / **Add by IP…**.
* **Master volume** knob.
* **Connect on launch** and **Start with Windows** switches.
* Footer links: audio source picker, data folder, log.

## Menu overview (right-click)

The classic tray menu offers the same actions: **Saved speakers** (per-speaker *Play here / Pair /
Set password / Forget*), **Nearby speakers**, **Play everywhere**, **Stop streaming**, **Volume (master)**,
**Audio source**, **Connect on launch**, **Start with Windows**, **Open data folder / View log**.

## Multi-room, stereo pairs and "Home" features – what works

* A **HomePod stereo pair** created in the Home app is advertised as **one** AirPlay speaker.
  HomePodTray streams to it once and the pair stays perfectly in sync (spatial / computational
  audio, room sensing and the bass/treble settings all run on the HomePods themselves).
* Streaming to **several separate speakers/pairs** at once is supported. Each gets its own
  AirPlay session fed from the same capture, so they will be close but may drift by a fraction
  of a second relative to each other. Apple's multi-room clock sync (PTP) is only available to
  Apple senders; no third-party implementation exists yet.
* Siri, Intercom, Home-hub automations etc. are configured in the Home app and keep working
  independently of this app.

## Technical notes

* Capture: WASAPI loopback of the chosen output (any channel count → stereo 16-bit).
* Transport: [pyatv](https://pyatv.dev) (AirPlay 2 / RAOP, HAP transient pairing, ALAC).
* Typical latency ≈ 2 s (inherent to AirPlay buffering) – fine for music, not for gaming/video lip-sync.
* Firewall: allow inbound UDP 5353 (mDNS) and the app's dynamic UDP ports for timing/control
  on the private profile. Windows will prompt once.

## Build from source

```powershell
git clone … ; cd HomePodTray
powershell -ExecutionPolicy Bypass -File build\build.ps1     # → dist\HomePodTray.exe + Setup
```

Requires Python 3.11+ and (for the installer) [Inno Setup 6](https://jrsoftware.org/isinfo.php)
(`choco install innosetup`). To run without building: `python HomePodTray.pyw`.

## Layout

```
homepod_tray/
  app.py        tray UI, menus, notifications
  airplay.py    pyatv worker – scan, pair, multi-speaker sessions, master + per-speaker volume
  ui.py         dark macOS-style panel, knobs, switches and dialogs (own Tk thread)
  capture.py    WASAPI loopback → live WAV stream (fan-out to N speakers)
  config.py     portable / AppData settings, saved speakers
  autostart.py  Run-key handling
  icons.py      Pillow-drawn tray icons (state coloured)
  dialogs.py    tiny tkinter prompts
build/
  build.ps1, HomePodTray.spec, installer.iss, make_icon.py
```
