#!/bin/sh
set -eu
umask 077

# The Android container creates this pair before its first boot. It stays outside
# both images; this container only reads the shared volume and uses a local copy.
key_directory=${ADB_KEY_DIRECTORY:-/adb-keys}
android_user_directory=${ANDROID_USER_HOME:-/home/node/.android}
ready_timeout=${ANDROID_READY_TIMEOUT:-600}
log_level=${APPIUM_LOG_LEVEL:-warn}
case "$log_level" in
    error|warn|info|debug) ;;
    *) echo 'APPIUM_LOG_LEVEL must be error, warn, info or debug.' >&2; exit 2 ;;
esac
case "$ready_timeout" in
    ''|*[!0-9]*) echo 'ANDROID_READY_TIMEOUT must be an integer from 0 to 1800.' >&2; exit 2 ;;
esac
if [ "$ready_timeout" -gt 1800 ]; then
    echo 'ANDROID_READY_TIMEOUT must be an integer from 0 to 1800.' >&2
    exit 2
fi
case "$key_directory:$android_user_directory" in
    /*:/*) ;;
    *) echo 'ADB key and Android user directories must be absolute paths.' >&2; exit 2 ;;
esac

deadline=$(($(date +%s) + ready_timeout))
wait_for_android() {
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "Timed out waiting for $1. Check the Android container and its local UI." >&2
        exit 1
    fi
    sleep 2
}

echo 'Waiting for the shared ADB key pair.'
while [ ! -s "$key_directory/adbkey" ] || [ ! -r "$key_directory/adbkey" ] \
      || [ ! -s "$key_directory/adbkey.pub" ] || [ ! -r "$key_directory/adbkey.pub" ]; do
    wait_for_android 'the readable ADB key pair in /adb-keys'
done

private_public=$(adb pubkey "$key_directory/adbkey" 2>/dev/null | awk 'NR == 1 {print $1}')
expected_public=$(awk 'NR == 1 {print $1}' "$key_directory/adbkey.pub")
if [ -z "$private_public" ] || [ "$private_public" != "$expected_public" ]; then
    echo 'The shared ADB private and public keys do not match. Existing keys were preserved.' >&2
    exit 1
fi

mkdir -p "$android_user_directory"
chmod 700 "$android_user_directory"
install -m 600 "$key_directory/adbkey" "$android_user_directory/adbkey"
install -m 600 "$key_directory/adbkey.pub" "$android_user_directory/adbkey.pub"
export ANDROID_USER_HOME="$android_user_directory"
export ADB_VENDOR_KEYS="$android_user_directory/adbkey"
export ANDROID_SERIAL=android:5555

adb start-server >/dev/null
echo 'Waiting for android:5555 to finish booting.'
authorization_notice=0
while :; do
    timeout 8 adb connect "$ANDROID_SERIAL" >/dev/null 2>&1 || true
    state=$(timeout 8 adb -s "$ANDROID_SERIAL" get-state 2>/dev/null || true)
    if [ "$state" = device ]; then
        boot=$(timeout 8 adb -s "$ANDROID_SERIAL" shell getprop sys.boot_completed 2>/dev/null | tr -d '\r' || true)
        if [ "$boot" = 1 ]; then
            break
        fi
    elif [ "$state" = unauthorized ] && [ "$authorization_notice" -eq 0 ]; then
        echo 'ADB authorization is pending. Confirm this connection in the Android UI if requested.' >&2
        authorization_notice=1
    fi
    wait_for_android 'the authenticated Android device to finish booting'
done

echo 'Android is ready; starting Appium on the private container network.'
exec appium --address 0.0.0.0 --port 4723 --base-path / --use-drivers uiautomator2 --log-level "$log_level"
