#!/bin/sh
# Part of Fivenines Monitoring. License LGPL-3.
# Render the Odoo Apps store banner (the listing's cover, card and big screenshot).
#
#   tools/render_banner.sh [out.png]
#
# Source: tools/store_banner/ (banner.html: the marketing pages' gradient, the
# Fivenines mark, the words, and the real "Odoo databases" page in a window;
# its own copy of that page, databases.png, the one the founder approved with
# banner B in 1.7). Headless Chrome at 1120x560, scale 1. Needs google-chrome
# (or chromium) and the network (the page loads Inter from Google Fonts).
set -eu
REPO=$(cd "$(dirname "$0")/.." && pwd)
OUT=${1:-$REPO/fivenines_monitoring/static/description/banner_screenshot.png}
CHROME=$(command -v google-chrome || command -v chromium || command -v chromium-browser || true)
[ -n "$CHROME" ] || { echo "google-chrome or chromium is needed" >&2; exit 1; }
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cp "$REPO/tools/store_banner/banner.html" "$REPO/tools/store_banner/logo-mark.svg" \
    "$REPO/tools/store_banner/databases.png" "$work/"
# the virtual time budget lets the web font and the images load before the shot
"$CHROME" --headless=new --disable-gpu --no-sandbox --hide-scrollbars \
    --user-data-dir="$work/profile" --window-size=1120,560 --force-device-scale-factor=1 \
    --virtual-time-budget=10000 --screenshot="$work/banner.png" "file://$work/banner.html" \
    >/dev/null 2>&1
mv "$work/banner.png" "$OUT"
echo "written $OUT"
