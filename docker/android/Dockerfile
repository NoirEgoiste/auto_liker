# syntax=docker/dockerfile:1
FROM ubuntu:24.04

ARG ACCEPT_ANDROID_SDK_LICENSES=no
ARG COMMAND_LINE_TOOLS_VERSION=15859902
ARG COMMAND_LINE_TOOLS_SHA256=4e4c464f145a7512b57d088ac6c278c03c9eea610886b35a5e0804e74eedf583

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN test "$ACCEPT_ANDROID_SDK_LICENSES" = yes || { \
      echo 'Read https://developer.android.com/studio/terms and explicitly set ACCEPT_ANDROID_SDK_LICENSES=yes.' >&2; \
      exit 1; \
    }
RUN test "$(dpkg --print-architecture)" = amd64 || { \
      echo 'The Google Play x86_64 emulator image requires an amd64 host.' >&2; exit 1; \
    }; \
    apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
      ca-certificates curl unzip openjdk-21-jdk-headless python3 tini socat \
      xvfb x11-utils x11vnc openbox novnc websockify \
      libasound2t64 libdbus-1-3 libegl1 libfontconfig1 libgl1 libnss3 libpulse0 \
      libvulkan1 mesa-vulkan-drivers libx11-6 libx11-xcb1 libxcb1 libxcb-cursor0 \
      libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-randr0 libxcb-render-util0 \
      libxcb-shape0 libxcb-xfixes0 libxcb-xinerama0 libxcb-xinput0 \
      libxcomposite1 libxcursor1 libxdamage1 libxfixes3 libxi6 libxkbcommon0 \
      libxkbcommon-x11-0 libxrandr2 libxrender1 libxshmfence1 libxtst6 \
    && rm -rf /var/lib/apt/lists/*

ENV ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    JAVA_HOME=/usr/lib/jvm/java-21-openjdk-amd64 \
    HOME=/home/android \
    ANDROID_USER_HOME=/home/android/.android \
    ANDROID_AVD_HOME=/home/android/.android/avd \
    DISPLAY=:99 \
    ADB_KEYS_DIR=/adb-keys \
    AVD_NAME=AutoLiker_Twinby \
    MEMORY_MIB=2048 \
    EMULATOR_CORES=2
ENV PATH="${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools:${ANDROID_HOME}/emulator:${PATH}"

RUN mkdir -p "$ANDROID_HOME/cmdline-tools" /tmp/android-command-line-tools \
    && curl --fail --location --retry 3 --output /tmp/android-tools.zip \
      "https://dl.google.com/android/repository/commandlinetools-linux-${COMMAND_LINE_TOOLS_VERSION}_latest.zip" \
    && printf '%s  %s\n' "$COMMAND_LINE_TOOLS_SHA256" /tmp/android-tools.zip | sha256sum --check --strict \
    && unzip -q /tmp/android-tools.zip -d /tmp/android-command-line-tools \
    && mv /tmp/android-command-line-tools/cmdline-tools "$ANDROID_HOME/cmdline-tools/latest" \
    && rm -rf /tmp/android-tools.zip /tmp/android-command-line-tools

# Only the licenses required by these selected SDK packages are answered. The
# explicit build argument above represents the operator's prior acceptance.
RUN (yes || true) | sdkmanager --sdk_root="$ANDROID_HOME" --channel=0 \
      'platform-tools' 'emulator' 'platforms;android-35' \
      'system-images;android-35;google_apis_playstore;x86_64' \
    && sdkmanager --sdk_root="$ANDROID_HOME" --list_installed > /opt/android-sdk-packages.txt \
    && rm -rf "$ANDROID_HOME/.temp" /root/.cache

RUN if ! getent group 1000 >/dev/null; then groupadd --gid 1000 android; fi \
    && if ! getent passwd 1000 >/dev/null; then \
         useradd --uid 1000 --gid 1000 --home-dir /home/android android; \
       fi \
    && mkdir -p /home/android/.android/avd /home/android/.cache /adb-keys \
    && chown -R 1000:1000 /home/android /adb-keys

COPY --chmod=755 docker/android/entrypoint.sh /usr/local/bin/twinby-android
COPY docker/android/recover_runtime_locks.py /usr/local/bin/recover_runtime_locks.py
COPY --chmod=755 docker/android/healthcheck.sh /usr/local/bin/twinby-android-health

USER 1000:1000
WORKDIR /home/android
EXPOSE 5555 6080
HEALTHCHECK --interval=10s --timeout=10s --start-period=180s --retries=12 \
  CMD ["/usr/local/bin/twinby-android-health"]
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/twinby-android"]
