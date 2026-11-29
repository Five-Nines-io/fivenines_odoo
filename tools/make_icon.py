"""Render the module icon (static/description/icon.png) from the Fivenines mark.

The mark is the design system's `Logo` component (fivenines_server,
docs/designs/ui-v2/design-system/components/bundle.js, also described in
assets/Logos/README.md as fivenines-mark.svg): an SVG on a 0 0 68 68 viewBox,

    <linearGradient x1=82.69 y1=8.229 x2=2.27 y2=58.474 userSpaceOnUse>
        #0F0F3A -> #27279B
    <circle cx=34 cy=34 r=32 fill=gradient stroke=#6D6DEA stroke-width=4>
    nine <circle fill=#6D6DEA> dots (DOTS below)

This script paints exactly that geometry (no redrawing, recolouring or
stretching), supersampled, and downsamples it to SIZE. Odoo's Apps card draws
the icon 70 CSS px wide: 140 px is crisp on 2x screens (Odoo 16's own icons are
140 px). Needs Pillow (an Odoo dependency):

    python3 tools/make_icon.py fivenines_monitoring/static/description/icon.png
"""
import sys

from PIL import Image, ImageDraw

SIZE = 140
SUPER = 8
VIEWBOX = 68.0
GRADIENT = ((82.69, 8.229), (2.27, 58.474), (0x0F, 0x0F, 0x3A), (0x27, 0x27, 0x9B))
RING = (0x6D, 0x6D, 0xEA)
DOTS = [(37.5, 13.5, 3), (30, 19, 2.5), (32, 28, 2.5), (41.5, 30.5, 2.5), (52.5, 39.5, 3.5),
        (44.5, 49.5, 4.5), (30.5, 52.5, 5.5), (47.5, 17.5, 3), (52.5, 27.5, 3)]


def render(size=SIZE, supersample=SUPER):
    big = size * supersample
    k = big / VIEWBOX  # viewBox units -> pixels

    # the gradient, as SVG computes it: t = projection on (x1,y1)->(x2,y2), clamped
    (x1, y1), (x2, y2), c0, c1 = GRADIENT
    dx, dy = x2 - x1, y2 - y1
    norm = dx * dx + dy * dy
    gradient = Image.new('RGB', (big, big))
    pixels = []
    for py in range(big):
        vy = (py + 0.5) / k - y1
        for px in range(big):
            t = (((px + 0.5) / k - x1) * dx + vy * dy) / norm
            t = 0.0 if t < 0 else 1.0 if t > 1 else t
            pixels.append(tuple(round(a + (b - a) * t) for a, b in zip(c0, c1)))
    gradient.putdata(pixels)

    def disc(draw, cx, cy, r, fill):
        draw.ellipse([(cx - r) * k, (cy - r) * k, (cx + r) * k, (cy + r) * k], fill=fill)

    image = Image.new('RGBA', (big, big), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    disc(draw, 34, 34, 34, RING + (255,))  # the stroke: 4 units centred on r=32 -> 30..34
    inner = Image.new('L', (big, big), 0)
    disc(ImageDraw.Draw(inner), 34, 34, 30, 255)  # the fill shows inside the stroke
    image.paste(gradient, (0, 0), inner)
    draw = ImageDraw.Draw(image)
    for cx, cy, r in DOTS:
        disc(draw, cx, cy, r, RING + (255,))
    return image.resize((size, size), Image.LANCZOS)


if __name__ == '__main__':
    render().save(sys.argv[1] if len(sys.argv) > 1 else 'icon.png', optimize=True)
