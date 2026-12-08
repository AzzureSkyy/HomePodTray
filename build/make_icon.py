"""Generate build/HomePodTray.ico from the Pillow-drawn tray icon."""

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from homepod_tray.icons import icon_sizes  # noqa: E402

out = ROOT / "build" / "HomePodTray.ico"
out.parent.mkdir(exist_ok=True)
images = icon_sizes()
images[-1].save(out, format="ICO", sizes=[im.size for im in images], append_images=images[:-1])
print(f"wrote {out}")
