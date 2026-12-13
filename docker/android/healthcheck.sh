#!/usr/bin/env bash
set -euo pipefail

case "${ANDROID_VIEWER:-vnc}" in
    vnc|scrcpy) ;;
    *) printf 'ANDROID_VIEWER must be vnc or scrcpy.\n' >&2; exit 2 ;;
esac

[[ "$(timeout 3 adb -s emulator-5556 get-state 2>/dev/null)" == device ]]
[[ "$(timeout 3 adb -s emulator-5556 shell getprop sys.boot_completed 2>/dev/null | tr -d '\r')" == 1 ]]
if [[ "${ANDROID_VIEWER:-vnc}" == vnc ]]; then
    curl --fail --silent --max-time 2 http://127.0.0.1:6080/vnc.html >/dev/null
fi
