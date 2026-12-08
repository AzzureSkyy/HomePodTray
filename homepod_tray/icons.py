"""Tray icons drawn with Pillow (no external image assets needed)."""

from __future__ import annotations

from PIL import Image, ImageDraw

COLORS = {
    "idle": (150, 150, 150, 255),
    "connecting": (240, 180, 40, 255),
    "streaming": (60, 200, 100, 255),
    "error": (225, 70, 70, 255),
}


def speaker_icon(state: str = "idle", size: int = 64) -> Image.Image:
    """A HomePod-ish rounded cylinder with a state-coloured top glow."""
    color = COLORS.get(state, COLORS["idle"])
    s = size
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    body = (int(s * 0.22), int(s * 0.14), int(s * 0.78), int(s * 0.92))
    d.rounded_rectangle(body, radius=int(s * 0.22), fill=(70, 70, 75, 255))

    # mesh texture
    for y in range(body[1] + int(s * 0.1), body[3] - int(s * 0.08), max(2, s // 16)):
        d.line((body[0] + int(s * 0.07), y, body[2] - int(s * 0.07), y), fill=(95, 95, 100, 255), width=1)

    glow = (int(s * 0.32), int(s * 0.17), int(s * 0.68), int(s * 0.33))
    d.ellipse(glow, fill=color)
    if state == "streaming":
        for i, r in enumerate((0.12, 0.2)):
            box = (
                int(s * (0.5 - r)), int(s * (0.08 - r * 0.6)),
                int(s * (0.5 + r)), int(s * (0.08 + r * 0.6)),
            )
            d.arc(box, start=200, end=340, fill=color, width=max(1, s // 20 - i))
    return img


def icon_sizes() -> list[Image.Image]:
    return [speaker_icon("idle", n) for n in (16, 24, 32, 48, 64, 128, 256)]
