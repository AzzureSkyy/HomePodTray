# HomePodTray

Stream your Windows desktop audio to one or more HomePods from a small system-tray app,
the way an iPhone does from the AirPlay sheet: HomePods are discovered automatically, you
tap **Connect**, the HomePod reads a 4-digit code aloud the first time, and from then on it
just plays. No Apple software needed.

## Three ways to run

| | Portable exe | Portable folder | Installer |
|---|---|---|---|
| File | `HomePodTray.exe` | `HomePodTray-portable-1.1.0.zip` | `HomePodTray-Setup-1.1.0.exe` |
| Install | none – run it from any folder / USB stick | none – unzip anywhere, run `HomePodTray.exe` | choose a directory, Start-menu + optional desktop shortcut |
| Settings & credentials | stored **next to the exe** (`HomePodTray.json`, `pyatv.conf`, `HomePodTray.log`) | same, next to the exe | stored in `%LOCALAPPDATA%\HomePodTray` |
| Uninstall | delete the file | delete the folder | *Uninstall HomePodTray* in Settings → Apps (also removes `%LOCALAPPDATA%\HomePodTray` and the autostart entry) |

The single exe unpacks itself to `%TEMP%` on every launch; if your antivirus ever interrupts that
("Failed to import encodings module" / "failed to start embedded python interpreter"), simply
launch it again, or use the portable folder / installer, which need no unpacking step.

All builds have a **Start with Windows** switch in the panel and tray menu.

## First run

1. **Left-click** the tray icon. HomePods on your network are already listed under **Nearby**
   (the app scans on launch and whenever the panel opens; **Scan again** forces a rescan).
2. Press **Connect** next to a HomePod. It is remembered under **My HomePods** and starts
   playing straight away.
3. If the HomePod is set to verify new devices it **reads a 4-digit code aloud** – type it into
   the dialog that appears. This happens once per HomePod; the pairing is stored (encrypted)
   and later connections are silent. A password prompt only appears if *Require Password*
   is enabled for that HomePod in the Home app.
4. Flip a HomePod's switch to start/stop it. Flip several to play on more than one at once,
   or use the **Everywhere** switch to play on all of them.
5. The **Master volume** knob sets every speaker's level; each card also has its own small
   knob for a per-speaker offset (drag up/down, scroll, double-click to reset to 50 %).
   Windows volume still applies on top.

If a HomePod reports that it *only allows people sharing its Home*: Home app → long-press the
HomePod → *Settings* → **Allow Speaker & TV Access** → *Everyone* or *Anyone on the Same Network*.
Use **Re-pair…** in a HomePod's ⋯ menu if it was reset or the stored pairing stops working;
the app also re-pairs by itself once if the HomePod rejects the stored credentials.

## Privacy – what the app keeps

* Discovery is mDNS-only, exactly like iOS – there is no *Add by IP* and no IP address is ever
  stored, logged or shown. A HomePod is remembered only by its AirPlay identity, name and model.
* The app introduces itself to the HomePod as an iPhone named `HomePodTray` (not your PC's
  hostname) and sends generic now-playing metadata ("Desktop audio").
* Pairing credentials (`pyatv.conf`) are encrypted with Windows DPAPI, readable only by your
  Windows account on this PC. A plaintext file from 1.0 is converted automatically.
* The log (`HomePodTray.log`) contains connection states and speaker names only.

## Control panel (left-click)

A dark, macOS-style popover near the tray with:

* **My HomePods** – one card per remembered HomePod: status dot, model, ⋯ menu (Re-pair / Forget),
  volume knob and on/off switch. **Everywhere** switch appears once you have two or more.
* **Nearby** – HomePods found on the network with a **Connect** button; **Scan again**.
* **Master volume** knob.
* **Connect on launch** and **Start with Windows** switches.
* Footer links: audio source picker, data folder, log.

## Menu overview (right-click)

The classic tray menu offers the same actions: **My HomePods** (per-speaker *Play here / Re-pair /
Forget*), **Nearby HomePods**, **Play everywhere**, **Stop streaming**, **Volume (master)**,
**Audio source**, **Connect on launch**, **Start with Windows**, **Open data folder / View log**.

Only HomePods are listed. To see other AirPlay speakers as well, set `"homepod_only": false`
in `HomePodTray.json`.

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
* Transport: [pyatv](https://pyatv.dev) (AirPlay 2 / RAOP, HAP pairing with the spoken code or
  transient pairing for open-access HomePods, ALAC).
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
  airplay.py    pyatv worker – HomePod discovery, inline pairing, multi-speaker sessions, volume
  storage.py    DPAPI-encrypted pyatv credential store
  ui.py         dark macOS-style panel, knobs, switches and dialogs (own Tk thread)
  capture.py    WASAPI loopback → live WAV stream (fan-out to N speakers)
  config.py     portable / AppData settings, remembered HomePods (no addresses)
  autostart.py  Run-key handling
  icons.py      Pillow-drawn tray icons (state coloured)
  dialogs.py    tiny tkinter prompts
build/
  build.ps1, HomePodTray.spec, installer.iss, make_icon.py
```
