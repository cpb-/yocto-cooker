#!/bin/sh
set -eu
printf '%s|%s\n' "$1" "$BUILD_NAME" >> attest-hooks.log
if [ "$1" = "post-build" ]; then
    printf 'signed-by-post-build-hook\n' >> tmp/deploy/images/qemu/install.wic
fi
if [ "$1" = "post-attest" ]; then
    test -f "$ATTESTATION_FILE"
fi
