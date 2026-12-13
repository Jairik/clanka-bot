# OpenRGB and the Clanka lights TUI

The `lights` MCP service can drive one or more OpenRGB controllers on the
desktop alongside the saved BLE strips. OpenRGB stays on the desktop; the Pi
owns the saved-device list and all commands. The TUI on Arch is a thin SSH
client.

```mermaid
flowchart LR
  T[TUI on Arch] -->|SSH| P[Pi lights helper]
  P --> L[lights MCP]
  L -->|BLE| B[Lotus / HappyLighting]
  L -->|TCP 6742 over tailnet| O[OpenRGB SDK on Arch]
  O --> C[Case RGB]
```

## Desktop: run the OpenRGB SDK server

Start OpenRGB headless and bind it to the tailnet address, not `0.0.0.0`:

```sh
QT_QPA_PLATFORM=offscreen openrgb --server \
  --server-host 100.115.149.100 --server-port 6742 --noautoconnect
```

Keep one server only: the GUI's SDK server or this headless process, never
both. A user unit makes it survive logout:

```ini
# ~/.config/systemd/user/openrgb.service
[Unit]
Description=OpenRGB SDK server
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
Environment=QT_QPA_PLATFORM=offscreen
ExecStart=/usr/bin/openrgb --server --server-host 100.115.149.100 --server-port 6742 --noautoconnect
Restart=on-failure

[Install]
WantedBy=default.target
```

```sh
systemctl --user daemon-reload
systemctl --user enable --now openrgb.service
ss -ltn | grep 6742
```

The SDK has **no authentication**. Scope the tailnet ACL so only the Pi can
reach the desktop on port 6742, and never bind the server to `0.0.0.0`.

## Pi: save the controller

The `lights` service joins the non-internal `lights-egress` bridge only for this
path. Add the controller to the private Compose `.env` (back it up first):

```sh
CLANKA_LIGHTS_OPENRGB_DEVICES='[{"host":"100.115.149.100","port":6742,"name":"PC case","controller":"ASRock B360M IB-R1"}]'
```

Use the tailnet IP, not a `*.ts.net` name: the container's Docker DNS does not
resolve MagicDNS. Then reload the service:

```sh
docker compose --profile lights up -d --wait lights
```

Verify from the core:

```sh
docker compose exec -T core /opt/hermes/.venv/bin/python - <<'PY'
import json, urllib.request
from dotenv import dotenv_values
env = dotenv_values('/opt/data/.env')
req = urllib.request.Request(
    'http://lights:8790/mcp',
    json.dumps({'jsonrpc':'2.0','id':1,'method':'tools/call',
                'params':{'name':'lights_list','arguments':{}}}).encode(),
    {'Authorization':'Bearer '+env['LIGHTS_MCP_TOKEN'],'Content-Type':'application/json'},
)
print(json.load(urllib.request.urlopen(req))['result']['content'][0]['text'])
PY
```

`lights_set` with `device` set to the saved name, or omitted for all. Power off
is a black RGB write; brightness scales the last colour. Modes remain BLE-only.
OpenRGB controllers do not report physical state, so the result is still
"command sent".

## TUI

On Arch, from a clone of this repo:

```sh
python3 scripts/lights-tui.py --host rbpi@pi.tail9fc2ef.ts.net
# If you have no plain SSH key for the Pi:
python3 scripts/lights-tui.py --ssh "tailscale ssh"
```

The TUI runs the Pi helper over SSH. It needs no token, Bluetooth access or
OpenRGB access on the Arch side. Keys:

| Key | Action |
| --- | --- |
| `o` / `x` | Power on / off |
| `c` | Colour palette, `0` warm white, `h` custom `#rrggbb` |
| `b` | Brightness 0-100 |
| `m` | Mode (BLE only; OpenRGB reports that it is unsupported) |
| `n` | Rename the selected light and reload the service |
| `a` | Target all lights instead of the selected one |
| `r` | Refresh the saved list |
| `q` | Quit |

`n` writes the same private `.env`, keeps a timestamped `.env.bak-*` beside it,
validates the result with the service parser, and recreates only the `lights`
container. If the reload fails, the helper restores the previous file.

For a non-interactive check:

```sh
python3 scripts/lights-tui.py --check
```
