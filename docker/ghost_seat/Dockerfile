FROM python:3.11-slim

ENV DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    xvfb \
    xdotool \
    python3-tk \
    procps \
    && rm -rf /var/lib/apt/lists/*

LABEL fractalpus.ghost_seat="true"

WORKDIR /opt/ghost_seat
COPY seat_controller.py /opt/ghost_seat/seat_controller.py

ENTRYPOINT ["python3", "/opt/ghost_seat/seat_controller.py"]
