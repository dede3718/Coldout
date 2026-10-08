"""Render app/static/logo.svg's design to PNG + Windows .ico with Pillow (same geometry, drawn 4x and scaled down).

Run: python tools/make_logo_png.py
"""
import math
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
S = 4  # supersampling factor
N = 512 * S


def lerp(a, b, t):
    return tuple(round(x + (y - x) * t) for x, y in zip(a, b))


def render() -> Image.Image:
    top, bottom = (0x3B, 0x8B, 0xFF), (0x17, 0x48, 0xC9)
    # Diagonal gradient (top-left -> bottom-right), like the SVG's linearGradient.
    gradient = Image.new("RGB", (N, N))
    px = gradient.load()
    for y in range(N):
        for x in range(0, N, 4):
            colour = lerp(top, bottom, (x + y) / (2 * N))
            for dx in range(4):
                px[x + dx, y] = colour
    mask = Image.new("L", (N, N), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, N - 1, N - 1], radius=112 * S, fill=255)
    img = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    img.paste(gradient, (0, 0), mask)

    draw = ImageDraw.Draw(img)
    cx = cy = 256 * S

    def point(x, y, angle):
        a = math.radians(angle)
        return (cx + (x * math.cos(a) - y * math.sin(a)) * S, cy + (x * math.sin(a) + y * math.cos(a)) * S)

    def stroke(points, width):
        w = width * S
        draw.line(points, fill="white", width=round(w))
        for p in points:  # round caps and joins
            draw.ellipse([p[0] - w / 2, p[1] - w / 2, p[0] + w / 2, p[1] + w / 2], fill="white")

    for k in range(6):  # same arm as in logo.svg, rotated six times around the centre
        angle = 60 * k
        stroke([point(0, 0, angle), point(0, -176, angle)], 28)
        stroke([point(-54, -138, angle), point(0, -84, angle), point(54, -138, angle)], 28)
    return img.resize((512, 512), Image.LANCZOS)


if __name__ == "__main__":
    logo = render()
    logo.save(ROOT / "app" / "static" / "logo.png")
    logo.save(ROOT / "coldout.ico", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    print("wrote app/static/logo.png and coldout.ico")
