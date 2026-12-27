#!/usr/bin/env bash
# Repair a retired BIOS image in place only after checking its exact source.
set -euo pipefail
image=alpine3.20.qcow2
original=570b210f1c5e272d64850da8cf72dad3ddd151c6f662fb875e8ddedf609d4d9e
IMAGE="$image" TAG=alpine python3 .github/scripts/published_image_suite.py download
if ! echo "$original  $image" | sha256sum --check --status; then
    echo 'Archived image has changed. Validate it without overwriting the release.'
    python3 .github/scripts/hosted_image_test.py --file "$image" --runtime qemu
    exit 0
fi
timeout 20m virt-customize --no-network -a "$image" --run .github/scripts/rebuild_alpine_initramfs.sh
bash .github/scripts/sanitize_guest.sh "$image"
qemu-img check "$image"
python3 .github/scripts/hosted_image_test.py --file "$image" --runtime qemu
python3 .github/scripts/release_assets.py alpine "$image"
