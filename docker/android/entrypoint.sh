#!/usr/bin/env bash
set -Eeuo pipefail

AVD_NAME="${AVD_NAME:-AutoLiker_Twinby}"
ANDROID_AVD_HOME="${ANDROID_AVD_HOME:-$HOME/.android/avd}"
ADB_KEYS_DIR="${ADB_KEYS_DIR:-/adb-keys}"
MEMORY_MIB="${MEMORY_MIB:-2048}"
EMULATOR_CORES="${EMULATOR_CORES:-2}"
ANDROID_VIEWER="${ANDROID_VIEWER:-vnc}"
SYSTEM_IMAGE='system-images;android-35;google_apis_playstore;x86_64'
LOCAL_SERIAL='emulator-5556'

fail() { printf 'Twinby Android: %s\n' "$*" >&2; exit 2; }

validate_settings() {
    [[ "$ANDROID_VIEWER" == vnc || "$ANDROID_VIEWER" == scrcpy ]] \
        || fail 'ANDROID_VIEWER must be vnc or scrcpy.'
    [[ "$AVD_NAME" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$ ]] || fail 'Invalid AVD_NAME.'
    [[ "$MEMORY_MIB" =~ ^[0-9]+$ ]] && (( MEMORY_MIB >= 1024 && MEMORY_MIB <= 8192 )) \
        || fail 'MEMORY_MIB must be between 1024 and 8192.'
    [[ "$EMULATOR_CORES" =~ ^[0-9]+$ ]] && (( EMULATOR_CORES >= 1 && EMULATOR_CORES <= 8 )) \
        || fail 'EMULATOR_CORES must be between 1 and 8.'
}

ensure_adb_keys() {
    umask 077
    mkdir -p "$ADB_KEYS_DIR" "$HOME/.android"
    if [[ ! -s "$ADB_KEYS_DIR/adbkey" || ! -s "$ADB_KEYS_DIR/adbkey.pub" ]]; then
        [[ ! -e "$ADB_KEYS_DIR/adbkey" && ! -e "$ADB_KEYS_DIR/adbkey.pub" ]] \
            || fail 'The shared ADB key pair is incomplete; existing keys were preserved.'
        [[ ! -e "$ANDROID_AVD_HOME/$AVD_NAME.ini" && ! -e "$ANDROID_AVD_HOME/$AVD_NAME.avd" ]] \
            || fail 'The AVD exists but its shared ADB keys are missing; restore the ADB key volume.'
        adb keygen "$ADB_KEYS_DIR/adbkey"
    fi
    chmod 600 "$ADB_KEYS_DIR/adbkey"
    for name in adbkey adbkey.pub; do
        local destination="$HOME/.android/$name"
        if [[ -e "$destination" && ! -L "$destination" ]]; then
            cmp --silent "$ADB_KEYS_DIR/$name" "$destination" \
                || fail "Existing $name differs from the shared ADB key; it was preserved."
            rm -- "$destination"
        fi
        ln -sfn -- "$ADB_KEYS_DIR/$name" "$destination"
    done
}

ensure_avd() {
    mkdir -p "$ANDROID_AVD_HOME"
    local descriptor="$ANDROID_AVD_HOME/$AVD_NAME.ini"
    local directory="$ANDROID_AVD_HOME/$AVD_NAME.avd"
    if [[ -f "$descriptor" && -d "$directory" ]]; then
        printf 'Reusing Android device %s.\n' "$AVD_NAME"
        return
    fi
    [[ ! -e "$descriptor" && ! -e "$directory" ]] \
        || fail 'The saved AVD is incomplete; it was preserved for diagnosis.'
    printf 'no\n' | avdmanager create avd --name "$AVD_NAME" --package "$SYSTEM_IMAGE" --device pixel_5
    [[ -f "$descriptor" && -d "$directory" ]] || fail 'AVD Manager did not create the selected device.'
}

recover_runtime_locks() {
    python3 "$(dirname -- "${BASH_SOURCE[0]}")/recover_runtime_locks.py" \
        "$ANDROID_AVD_HOME/$AVD_NAME.avd"
}

start_viewer() {
    [[ "$ANDROID_VIEWER" == vnc ]] || return 0
    # children belongs to main; these services share its shutdown handling.
    Xvfb "$DISPLAY" -screen 0 1440x1200x24 -nolisten tcp -ac &
    children+=("$!")
    local display_ready=false
    for _ in {1..40}; do
        if xdpyinfo -display "$DISPLAY" >/dev/null 2>&1; then display_ready=true; break; fi
        sleep 0.25
    done
    [[ "$display_ready" == true ]] || fail 'The virtual display did not start.'
    openbox --sm-disable &
    children+=("$!")
    x11vnc -display "$DISPLAY" -localhost -rfbport 5900 -forever -shared -nopw -quiet &
    children+=("$!")
    websockify --web /usr/share/novnc --heartbeat 30 0.0.0.0:6080 localhost:5900 &
    children+=("$!")
}

run_emulator() {
    local -a arguments=(
        -avd "$AVD_NAME" -port 5556 -accel on -gpu software
        -memory "$MEMORY_MIB" -cores "$EMULATOR_CORES"
        -no-snapshot -no-audio -no-boot-anim -no-metrics
    )
    if [[ "$ANDROID_VIEWER" == scrcpy ]]; then arguments+=(-no-window); fi
    exec emulator "${arguments[@]}"
}

main() {
    validate_settings
    [[ -c /dev/kvm && -r /dev/kvm && -w /dev/kvm ]] \
        || fail 'KVM is unavailable. Pass /dev/kvm and add its host group ID to this container.'
    emulator -accel-check || fail 'KVM exists but the emulator cannot use it.'
    ensure_adb_keys
    ensure_avd
    recover_runtime_locks

    local emulator_pid=''
    local -a children=()
    cleanup() {
        trap - EXIT TERM INT
        if [[ -n "$emulator_pid" ]] && kill -0 "$emulator_pid" 2>/dev/null; then
            timeout 5 adb -s "$LOCAL_SERIAL" emu kill >/dev/null 2>&1 || true
            for _ in {1..20}; do
                kill -0 "$emulator_pid" 2>/dev/null || break
                sleep 1
            done
        fi
        if (( ${#children[@]} )); then
            kill -TERM "${children[@]}" 2>/dev/null || true
            for pid in "${children[@]}"; do wait "$pid" 2>/dev/null || true; done
        fi
        adb kill-server >/dev/null 2>&1 || true
    }
    trap cleanup EXIT
    trap 'exit 0' TERM INT

    start_viewer

    adb start-server
    run_emulator &
    emulator_pid="$!"
    children+=("$emulator_pid")
    # Keep ADB authentication intact. The optional desktop override publishes
    # this relay on host loopback only; the base Compose keeps it internal.
    socat TCP-LISTEN:5555,bind=0.0.0.0,fork,reuseaddr TCP:127.0.0.1:5557 &
    children+=("$!")
    if [[ "$ANDROID_VIEWER" == vnc ]]; then
        printf 'Android UI: /vnc.html?autoconnect=true&resize=scale on port 6080.\n'
    else
        printf 'Android UI: scrcpy via the authenticated ADB connection.\n'
    fi
    local status=0
    wait -n "${children[@]}" || status="$?"
    printf 'An Android service component exited (status %s); stopping the container.\n' "$status" >&2
    cleanup
    return "$status"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then main "$@"; fi
