FROM ubuntu:24.04

ARG DEBIAN_FRONTEND=noninteractive
ARG SHEP_UID=1000
ARG SHEP_GID=1000
ENV RUSTUP_HOME=/opt/rustup CARGO_HOME=/opt/cargo
ENV PATH=/opt/cargo/bin:/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl git build-essential cmake pkg-config perl unzip xz-utils \
    libssl-dev libdbus-1-dev libx11-dev libxcursor-dev libxrandr-dev libxi-dev \
    libxkbcommon-dev libxkbcommon-x11-dev libwayland-dev libgl1-mesa-dev \
    libvulkan1 mesa-vulkan-drivers libgl1-mesa-dri libegl1 \
    python3 python3-pil python3-gi python3-dbus gir1.2-gtk-3.0 \
    xvfb xauth x11-utils xdotool zenity xclip dbus dbus-x11 dbus-user-session systemd \
    gnome-shell ubuntu-session gnome-settings-daemon \
    gnome-shell-extension-ubuntu-dock gnome-shell-extension-appindicator \
    gjs gir1.2-notify-0.7 libgtk-3-0t64 libnss3 libasound2t64 \
    libatk-bridge2.0-0t64 libdrm2 libgbm1 libcups2t64 \
    poppler-utils imagemagick fonts-dejavu-core fonts-liberation fonts-ubuntu \
    fonts-noto-core fonts-noto-color-emoji desktop-file-utils xdg-utils \
    procps psmisc util-linux locales \
    && rm -rf /var/lib/apt/lists/*

# Versioned upstream downloads are verified before execution or extraction.
RUN curl --fail --location --proto '=https' --tlsv1.2 --connect-timeout 15 --max-time 180 --retry 2 \
      https://static.rust-lang.org/rustup/archive/1.29.3/x86_64-unknown-linux-gnu/rustup-init -o /tmp/rustup-init \
    && echo 'b1c8cb14e30889e7e2999e6b69e62d9e9b9ffc0f4df8180564d306d9680e6c55  /tmp/rustup-init' | sha256sum --check --strict \
    && chmod +x /tmp/rustup-init \
    && /tmp/rustup-init -y --no-modify-path --profile minimal --default-toolchain 1.96.0 --component rustfmt --component clippy \
    && chmod -R a+rX /opt/rustup /opt/cargo \
    && rm /tmp/rustup-init

RUN curl --fail --location --proto '=https' --tlsv1.2 --connect-timeout 15 --max-time 180 --retry 2 \
      https://nodejs.org/dist/v24.22.3/node-v24.22.3-linux-x64.tar.xz -o /tmp/node.tar.xz \
    && echo '4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb  /tmp/node.tar.xz' | sha256sum --check --strict \
    && tar -xJf /tmp/node.tar.xz --strip-components=1 -C /usr/local \
    && rm /tmp/node.tar.xz

# Ubuntu's chromium package delegates to snap, which is unsuitable here.
RUN curl --fail --location --proto '=https' --tlsv1.2 --connect-timeout 15 --max-time 180 --retry 2 \
      https://storage.googleapis.com/chrome-for-testing-public/158.0.8127.88/linux64/chrome-linux64.zip -o /tmp/chrome.zip \
    && echo '59e3b43f8b3aaa292238fbdcfb36a93127debd53e212510dcdc2cc8812b4b57e  /tmp/chrome.zip' | sha256sum --check --strict \
    && unzip -q /tmp/chrome.zip -d /opt \
    && ln -s /opt/chrome-linux64/chrome /usr/local/bin/google-chrome \
    && rm /tmp/chrome.zip

RUN if id ubuntu >/dev/null 2>&1; then userdel --remove ubuntu; fi \
    && if ! getent group "$SHEP_GID" >/dev/null; then groupadd --gid "$SHEP_GID" shep; fi \
    && useradd --uid "$SHEP_UID" --gid "$SHEP_GID" --create-home shep \
    && touch /etc/shep-desktop-ci
ENV HOME=/home/shep LANG=C.UTF-8 LC_ALL=C.UTF-8
ENV CARGO_BUILD_JOBS=4 CARGO_HOME=/workspace/artifacts/ci/cargo
USER shep
WORKDIR /workspace
