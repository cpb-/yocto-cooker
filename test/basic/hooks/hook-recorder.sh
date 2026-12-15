#!/bin/sh
set -eu

printf '%s|%s|%s\n' "$1" "${BUILD_NAME-}" "${HOOK_VALUE-}" >> hooks.log
exit "${2:-0}"
