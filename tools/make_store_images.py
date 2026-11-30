"""Render the Odoo Apps store's cover image, static/description/banner.png.

    python3 tools/make_store_images.py fivenines_monitoring/static/description

banner.png (1120x560) is the store's cover image (the manifest's `images` key,
first entry): the Fivenines mark (tools/make_icon.py, the design system's Logo),
the name, and the marketing page's headline. The screenshots are real captures,
not generated here (docs/apps-store.md says where they come from).

Needs Pillow and the Liberation Sans fonts (fonts-liberation).
"""
import os
import sys

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from make_icon import render as render_mark  # noqa: E402

FONTS = '/usr/share/fonts/truetype/liberation/'
NAVY_DARK, NAVY = (0x0F, 0x0F, 0x3A), (0x27, 0x27, 0x9B)
WHITE, SOFT = (255, 255, 255), (0xC9, 0xC9, 0xF5)


def font(bold, size):
    return ImageFont.truetype(FONTS + ('LiberationSans-Bold.ttf' if bold else 'LiberationSans-Regular.ttf'), size)


def gradient(size, c0, c1):
    w, h = size
    image = Image.new('RGB', size)
    pixels = []
    for y in range(h):
        for x in range(w):
            t = min(1.0, max(0.0, (x / w) * 0.7 + (y / h) * 0.3))
            pixels.append(tuple(round(a + (b - a) * t) for a, b in zip(c0, c1)))
    image.putdata(pixels)
    return image


def banner(path):
    w, h = 1120, 560
    image = gradient((w, h), NAVY_DARK, NAVY).convert('RGBA')
    mark = render_mark(size=300)
    image.alpha_composite(mark, (90, (h - 300) // 2))
    draw = ImageDraw.Draw(image)
    x = 450
    draw.text((x, 170), 'Fivenines', font=font(True, 72), fill=WHITE)
    draw.text((x, 252), 'Monitoring for Odoo', font=font(False, 44), fill=WHITE)
    draw.text((x, 330), "Every client's Odoo, on one screen", font=font(False, 30), fill=SOFT)
    draw.text((x, 372), 'Odoo 16 to 20, Odoo.sh and self-hosted', font=font(False, 26), fill=SOFT)
    image.convert('RGB').save(path, optimize=True)


if __name__ == '__main__':
    out = sys.argv[1] if len(sys.argv) > 1 else '.'
    banner(os.path.join(out, 'banner.png'))
    print('written in', out)
