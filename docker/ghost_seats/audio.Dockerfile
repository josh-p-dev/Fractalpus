FROM debian:bookworm-slim

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute \
    GHOST_SEAT_ISOLATION=container_virtual_display

RUN apt-get update && apt-get install -y --no-install-recommends \
    lmms \
    fluid-soundfont-gm \
    timgm6mb-soundfont \
    xvfb \
    xdotool \
    x11-utils \
    wmctrl \
    openbox \
    libxtst6 \
    pulseaudio \
    alsa-utils \
    ffmpeg \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /workspace

CMD ["sh", "-c", "Xvfb :99 -screen 0 1920x1080x24 & sleep 1 && openbox & sleep 0.5 && pulseaudio --start --exit-idle-time=-1 || true; exec lmms --allowroot"]
