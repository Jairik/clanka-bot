# One resident Bleak process. It holds no credentials in the image: the
# service-local MCP bearer and the saved device list come from Compose.
FROM python:3.12-slim

COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

WORKDIR /app
COPY . /app/lights

# Compose runs this as the host UID that owns the BlueZ D-Bus access, the same
# UID the legacy assistant used. The image has no writable application state.
USER 1000:1000
ENV HOME=/tmp PYTHONUNBUFFERED=1
EXPOSE 8790 8791
ENTRYPOINT ["python", "-m", "lights.mcp"]
