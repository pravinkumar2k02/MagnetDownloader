# -*- coding: utf-8 -*-
"""
Draws the app icon (a horseshoe magnet pulling a download arrow) and writes
assets/app.ico (multi-size, for the .exe / window / tray) and assets/app.png.

Run:  python tools/make_icon.py          (needs Pillow; the built app does NOT need this)
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter

S = 1024                       # drawing size; everything is supersampled down afterwards
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "assets"


def lerp(a, b, t):
    return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))


def gradient_square(size, top, bottom):
    g = Image.new("RGB", (1, size))
    for y in range(size):
        g.putpixel((0, y), lerp(top, bottom, y / (size - 1)))
    return g.resize((size, size))


def rounded_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    ImageDraw.Draw(m).rounded_rectangle((0, 0, size - 1, size - 1), radius=radius, fill=255)
    return m


def build() -> Image.Image:
    # ── tile ──
    tile = gradient_square(S, (152, 168, 255), (84, 98, 232)).convert("RGBA")
    # soft highlight on the upper-left
    glow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((S * 0.05, -S * 0.55, S * 1.05, S * 0.35), fill=(255, 255, 255, 38))
    tile.alpha_composite(glow.filter(ImageFilter.GaussianBlur(120)))
    canvas = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    canvas.paste(tile, (0, 0), rounded_mask(S, int(S * 0.225)))

    # ── magnet geometry ──
    cx, cy = S // 2, 420            # centre of the arch
    R, r = 285, 150                 # outer / inner radius of the horseshoe
    leg_bottom = 700
    tip = 120                       # silver pole tip height

    def magnet_layer(body, tipcol):
        layer = Image.new("RGBA", (S, S), (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        # arch: outer half-disc minus inner half-disc
        d.pieslice((cx - R, cy - R, cx + R, cy + R), 180, 360, fill=body)
        d.pieslice((cx - r, cy - r, cx + r, cy + r), 180, 360, fill=(0, 0, 0, 0))
        # legs
        d.rectangle((cx - R, cy, cx - r, leg_bottom), fill=body)
        d.rectangle((cx + r, cy, cx + R, leg_bottom), fill=body)
        # silver pole tips
        d.rectangle((cx - R, leg_bottom - tip, cx - r, leg_bottom), fill=tipcol)
        d.rectangle((cx + r, leg_bottom - tip, cx + R, leg_bottom), fill=tipcol)
        # thin dark band where body meets the tip
        d.rectangle((cx - R, leg_bottom - tip - 10, cx - r, leg_bottom - tip), fill=(150, 40, 60, 255))
        d.rectangle((cx + r, leg_bottom - tip - 10, cx + R, leg_bottom - tip), fill=(150, 40, 60, 255))
        return layer

    magnet = magnet_layer((255, 96, 120, 255), (238, 241, 255, 255))

    # ── arrow inside the horseshoe ──
    arrow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    a = ImageDraw.Draw(arrow)
    shaft_w, head_w = 86, 250
    top_y, head_y, tip_y = cy - 40, 560, 790
    a.rectangle((cx - shaft_w // 2, top_y, cx + shaft_w // 2, head_y + 6), fill=(255, 255, 255, 255))
    a.polygon([(cx - head_w // 2, head_y), (cx + head_w // 2, head_y), (cx, tip_y)], fill=(255, 255, 255, 255))

    # ── soft drop shadow under both ──
    shadow = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    for layer in (magnet, arrow):
        sh = Image.new("RGBA", (S, S), (20, 24, 80, 0))
        sh.putalpha(layer.getchannel("A").point(lambda v: int(v * 0.55)))
        shadow.alpha_composite(sh)
    shadow = shadow.filter(ImageFilter.GaussianBlur(16))
    offset = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    offset.paste(shadow, (0, 18))
    canvas.alpha_composite(offset)
    canvas.alpha_composite(magnet)
    canvas.alpha_composite(arrow)

    # keep the shadow inside the rounded tile
    mask = rounded_mask(S, int(S * 0.225))
    clipped = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    clipped.paste(canvas, (0, 0), mask)
    return clipped


def main():
    OUT.mkdir(exist_ok=True)
    big = build()
    png = big.resize((512, 512), Image.LANCZOS)
    png.save(OUT / "app.png")
    sizes = [(16, 16), (20, 20), (24, 24), (32, 32), (40, 40), (48, 48), (64, 64), (128, 128), (256, 256)]
    big.resize((256, 256), Image.LANCZOS).save(OUT / "app.ico", sizes=sizes)
    print("wrote", OUT / "app.ico", "and", OUT / "app.png")


if __name__ == "__main__":
    main()
