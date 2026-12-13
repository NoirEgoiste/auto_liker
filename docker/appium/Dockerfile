ARG JAVA_IMAGE=eclipse-temurin:21-jdk-jammy
ARG NODE_IMAGE=node:24.22.3-bookworm-slim

FROM ${JAVA_IMAGE} AS java

FROM ${NODE_IMAGE}

ARG ACCEPT_ANDROID_SDK_LICENSES=no
ARG ANDROID_COMMAND_LINE_TOOLS=15859902
ARG ANDROID_COMMAND_LINE_TOOLS_SHA256=4e4c464f145a7512b57d088ac6c278c03c9eea610886b35a5e0804e74eedf583
ARG APPIUM_VERSION=3.9.1
ARG UIAUTOMATOR2_VERSION=8.7.3

ENV JAVA_HOME=/opt/java/openjdk \
    ANDROID_HOME=/opt/android-sdk \
    ANDROID_SDK_ROOT=/opt/android-sdk \
    ANDROID_USER_HOME=/home/node/.android \
    APPIUM_HOME=/home/node/.appium \
    NPM_CONFIG_CACHE=/home/node/.npm \
    ANDROID_READY_TIMEOUT=600
ENV PATH=${JAVA_HOME}/bin:${ANDROID_HOME}/cmdline-tools/latest/bin:${ANDROID_HOME}/platform-tools:${ANDROID_HOME}/emulator:${ANDROID_HOME}/build-tools/35.0.0:${PATH}

COPY --from=java /opt/java/openjdk /opt/java/openjdk

# The build flag is an acknowledgement by the operator, never an implied acceptance.
RUN test "${ACCEPT_ANDROID_SDK_LICENSES}" = yes || \
    (echo 'Set ACCEPT_ANDROID_SDK_LICENSES=yes only after accepting the Android SDK licence.' >&2; exit 1)

RUN apt-get update && apt-get install --yes --no-install-recommends \
      ca-certificates curl unzip libfontconfig1 libusb-1.0-0 procps tini \
    && rm -rf /var/lib/apt/lists/*

RUN curl --fail --location --retry 3 \
      "https://dl.google.com/android/repository/commandlinetools-linux-${ANDROID_COMMAND_LINE_TOOLS}_latest.zip" \
      --output /tmp/android-command-line-tools.zip \
    && printf '%s  %s\n' "${ANDROID_COMMAND_LINE_TOOLS_SHA256}" /tmp/android-command-line-tools.zip \
      | sha256sum --check --status \
    && mkdir -p "${ANDROID_HOME}/cmdline-tools" \
    && unzip -q /tmp/android-command-line-tools.zip -d "${ANDROID_HOME}/cmdline-tools" \
    && mv "${ANDROID_HOME}/cmdline-tools/cmdline-tools" "${ANDROID_HOME}/cmdline-tools/latest" \
    && rm /tmp/android-command-line-tools.zip \
    && printf '%s\n' y y y y y y y y | sdkmanager --sdk_root="${ANDROID_HOME}" \
      'platform-tools' 'emulator' 'build-tools;35.0.0'

RUN npm install --global --no-audit --no-fund --registry=https://registry.npmjs.org \
      "appium@${APPIUM_VERSION}" \
    && mkdir -p "${APPIUM_HOME}" "${ANDROID_USER_HOME}" /adb-keys \
    && chown -R node:node /home/node /adb-keys

USER node
WORKDIR /home/node

RUN appium driver install "uiautomator2@${UIAUTOMATOR2_VERSION}" \
    && appium driver list --installed

COPY --chmod=0755 docker/appium/entrypoint.sh /usr/local/bin/twinby-appium-entrypoint

# This port is reachable only on the private Compose network unless explicitly published.
EXPOSE 4723
HEALTHCHECK --interval=10s --timeout=5s --start-period=600s --retries=6 \
    CMD node -e "const http=require('node:http'); const r=http.get('http://127.0.0.1:4723/status',s=>{let b='';s.on('data',x=>b+=x);s.on('end',()=>{try{process.exit(s.statusCode===200&&JSON.parse(b).value.ready===true?0:1)}catch{process.exit(1)}})});r.setTimeout(3000,()=>{r.destroy();process.exit(1)});r.on('error',()=>process.exit(1));"

ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/twinby-appium-entrypoint"]
