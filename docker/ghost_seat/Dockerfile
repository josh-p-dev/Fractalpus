FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    xdotool \
    x11-apps \
    xterm \
    x11-utils \
    scrot \
    chromium \
    python3-tk \
    python3-pil \
    fonts-dejavu-core \
    procps \
    libgl1-mesa-dri \
    libegl1 \
    libvulkan1 \
    mesa-vulkan-drivers \
    libgbm1 \
    libx11-6 \
    libxext6 \
    libxtst6 \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

LABEL fractalpus.ghost_seat="true"

WORKDIR /opt/ghost_seat
COPY seat_controller.py /opt/ghost_seat/seat_controller.py

ENTRYPOINT ["python3", "/opt/ghost_seat/seat_controller.py"]
