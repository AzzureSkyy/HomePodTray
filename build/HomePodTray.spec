# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec: single-file, windowed HomePodTray.exe."""

import os
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# Python 3.15 ships "abi3t" compat stubs (python3t.dll) that PyInstaller does not
# pick up automatically; cryptography's _rust.pyd links against it.
extra_binaries = []
for candidate in (
    os.path.join(sys.base_prefix, "abi3t-compat", "python3t.dll"),
    os.path.join(sys.base_prefix, "python3t.dll"),
):
    if os.path.exists(candidate):
        extra_binaries.append((candidate, "."))
        break

hiddenimports = (
	collect_submodules("pyatv")
	+ collect_submodules("zeroconf")
	+ ["pystray._win32", "pyaudiowpatch", "miniaudio", "_miniaudio", "tkinter", "tkinter.font"]
)
datas = collect_data_files("pyatv") + collect_data_files("miniaudio") + collect_data_files("certifi")

a = Analysis(
	["..\\HomePodTray.pyw"],
	pathex=[".."],
	binaries=extra_binaries,
	datas=datas,
	hiddenimports=hiddenimports,
	hookspath=[],
	runtime_hooks=[],
	excludes=["matplotlib", "numpy", "scipy", "pandas", "IPython", "PyQt5", "PySide2", "test", "unittest"],
	noarchive=False,
)
pyz = PYZ(a.pure)

common = dict(
	name="HomePodTray",
	debug=False,
	bootloader_ignore_signals=False,
	strip=False,
	upx=False,
	console=False,
	icon="HomePodTray.ico",
	version="version_info.txt",
)

# HPT_ONEDIR=1 -> dist\HomePodTray-app\ (used by the installer: no temp extraction,
# instant start, AV-friendly). Default -> single portable dist\HomePodTray.exe.
if os.environ.get("HPT_ONEDIR") == "1":
	exe = EXE(pyz, a.scripts, [], exclude_binaries=True, **common)
	coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="HomePodTray-app")
else:
	exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], **common)
