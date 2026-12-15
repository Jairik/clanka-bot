# One resident Bleak process. It holds no credentials in the image: the
# service-local MCP bearer and the saved device list come from Compose.
FROM python:3.12-slim

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
# pactl reads the shared Pulse socket only to see whether the Echo sink is
# RUNNING; the service fails open if audio state is unavailable.
RUN apt-get update \
    && apt-get install -y --no-install-recommends pulseaudio-utils \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app/lights
# A fresh lights-state volume copies this owner, so presets are writable.
RUN mkdir /state && chown 1000:1000 /state

# Compose runs this as the host UID that owns the BlueZ D-Bus access, the same
# UID the legacy assistant used. The only writable state is /state (presets).
USER 1000:1000
ENV HOME=/tmp PYTHONUNBUFFERED=1
EXPOSE 8790 8791
ENTRYPOINT ["python", "-m", "lights.mcp"]
