#!/bin/sh
# Vendor pure-Python plugin deps into the project root, then zip a .mbp.
# The vendored dirs are .gitignore'd; they only exist long enough to get
# zipped into the bundle. Re-run when bumping TZDATA_VERSION.
#
# We zip the .mbp directly instead of using `mbc build` because mbc only
# includes files listed in maubot.yaml's `modules:` and `extra_files:`,
# and the `tzdata` package's resource layout (lots of subdirectories
# with timezone data files) is awkward to enumerate. Manual zip gives
# us full control; the .mbp format is just a zip with maubot.yaml +
# the plugin files at the root.
set -eu

TZDATA_VERSION=2025.2
PLUGIN_VERSION=$(awk '/^version:/ {print $2}' maubot.yaml)
OUTPUT="com.melonsmasher.gcal-v${PLUGIN_VERSION}.mbp"

rm -rf tzdata tzdata-*.dist-info "${OUTPUT}"

pip install \
    --quiet \
    --target=. \
    --no-deps \
    "tzdata==${TZDATA_VERSION}"

# .dist-info isn't needed at runtime, and __pycache__ holds .pyc files
# compiled for the LOCAL Python version (which probably differs from
# the maubot container's Python). Both would just bloat the .mbp.
rm -rf tzdata-*.dist-info
find tzdata -name __pycache__ -type d -exec rm -rf {} +

zip -qr "${OUTPUT}" \
    maubot.yaml \
    gcal.py \
    base-config.yaml \
    tzdata/

echo "Built: ${OUTPUT}"
