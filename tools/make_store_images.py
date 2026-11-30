"""Render the Odoo Apps store images of static/description/.

    python3 tools/make_store_images.py fivenines_monitoring/static/description

- banner.png (1120x560): the store's cover image (the manifest's `images`
  key, first entry): the Fivenines mark (tools/make_icon.py, the design
  system's Logo), the name, and the marketing page's headline.
- placeholder_databases.png, placeholder_database.png (1600x1000): stand-ins
  for screenshots of the real Fivenines Odoo pages, to be replaced before the
  listing is published (see docs/apps-store.md). They are named without the
  "_screenshot" suffix, so the store never shows one as the big screenshot.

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


def placeholder(path, title, lines):
    w, h = 1600, 1000
    image = Image.new('RGB', (w, h), (0xEE, 0xEE, 0xF3))
    draw = ImageDraw.Draw(image)
    draw.rectangle([20, 20, w - 20, h - 20], outline=(0x9A, 0x9A, 0xB0), width=6)
    draw.text((80, 380), 'PLACEHOLDER', font=font(True, 96), fill=(0x6D, 0x6D, 0xEA))
    draw.text((80, 510), title, font=font(True, 48), fill=(0x22, 0x22, 0x33))
    for i, line in enumerate(lines):
        draw.text((80, 590 + i * 50), line, font=font(False, 34), fill=(0x44, 0x44, 0x55))
    image.save(path, optimize=True)


if __name__ == '__main__':
    out = sys.argv[1] if len(sys.argv) > 1 else '.'
    banner(os.path.join(out, 'banner.png'))
    placeholder(os.path.join(out, 'placeholder_databases.png'),
                'Replace with: the Fivenines "Odoo databases" page',
                ['Every database with its environment, p95 and scheduled actions,',
                 'taken from a Fivenines dev server with planted data.'])
    placeholder(os.path.join(out, 'placeholder_database.png'),
                "Replace with: one Odoo database's page in Fivenines",
                ['Its errors with their message, slow pages and scheduled actions,',
                 'taken from a Fivenines dev server with planted data.'])
    print('written in', out)
