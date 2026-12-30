FROM debian:bookworm-slim

LABEL org.fractalpus.ghost_seat.type="browser" \
      org.fractalpus.ghost_seat.id="browser_seat" \
      org.fractalpus.ghost_seat.input_backends="xtest,uinput" \
      org.fractalpus.ghost_seat.gpu_passthrough="/dev/dri,nvidia" \
      org.fractalpus.ghost_seat.desktop1_interference="false"

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    WAYLAND_DISPLAY=wayland-0 \
    XDG_RUNTIME_DIR=/tmp/xdg-runtime \
    NVIDIA_VISIBLE_DEVICES=all \
    NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute \
    GHOST_SEAT_INPUT_BACKEND=uinput,xdotool_xtest \
    GHOST_SEAT_ISOLATION=container_virtual_display \
    GHOST_SEAT_GPU_DEVICE=/dev/dri

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    xvfb \
    x11-utils \
    xauth \
    openbox \
    weston \
    xdotool \
    libxtst6 \
    libevdev2 \
    libgl1-mesa-dri \
    mesa-vulkan-drivers \
    libegl1 \
    chromium \
    fonts-liberation \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p "${XDG_RUNTIME_DIR}" \
    && chmod 0700 "${XDG_RUNTIME_DIR}"

CMD ["sh", "-c", "Xvfb :99 -screen 0 1920x1080x24 -ac & sleep 1 && openbox & sleep 1 && exec chromium --no-sandbox --disable-gpu-sandbox"]
