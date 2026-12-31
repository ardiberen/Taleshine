"""Draws assets/icon.png and assets/icon.ico (sound bars on an open book). Needs Pillow."""
from pathlib import Path

from PIL import Image, ImageDraw

S = 1024
img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((8, 8, S - 8, S - 8), radius=190, fill="#2f6fe0")
heights = (150, 300, 430, 300, 150)
for i, h in enumerate(heights):
    x = 512 + (i - 2) * 120
    d.rounded_rectangle((x - 36, 400 - h // 2, x + 36, 400 + h // 2), radius=36, fill="white")
d.polygon([(150, 660), (490, 740), (490, 880), (150, 800)], fill="#cfe0ff")
d.polygon([(874, 660), (534, 740), (534, 880), (874, 800)], fill="#cfe0ff")
out = Path(__file__).resolve().parent
img.resize((512, 512), Image.LANCZOS).save(out / "icon.png")
img.save(out / "icon.ico", sizes=[(n, n) for n in (16, 20, 24, 32, 40, 48, 64, 128, 256)])
