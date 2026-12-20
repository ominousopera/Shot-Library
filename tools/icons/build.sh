#!/bin/sh
# Rebuild the program's icon (.icns) from the SVG file in this folder.
# Run it after changing the SVG:  sh tools/icons/build.sh
# Then rebuild the program:       uv run python -m tools.launcher install --force
# (macOS then asks again whether Shot Library may read the films drive: press Allow)
# Only tools that come with macOS are used: osascript (render.js) and iconutil.
set -eu

here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

name=shot-library
set_dir="$work/$name.iconset"
mkdir "$set_dir"
# Every size is drawn from the SVG, so small sizes stay sharp.
for size in 16 32 128 256 512; do
  osascript -l JavaScript "$here/render.js" "$here/$name.svg" "$set_dir/icon_${size}x${size}.png" "$size"
  osascript -l JavaScript "$here/render.js" "$here/$name.svg" "$set_dir/icon_${size}x${size}@2x.png" "$((size * 2))"
done
iconutil --convert icns --output "$here/$name.icns" "$set_dir"
echo "$here/$name.icns"
