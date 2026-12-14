"""Minimal browser control page for the saved lights.

A second listener next to the MCP endpoint. It serves one static page and a
two-route JSON API over the same ``LightService``, so the web page, Hermes and
the TUI share one BLE owner and one colour memory.

There is no login: the listener is published on host loopback only and reached
through ``tailscale serve``, so the tailnet is the trust boundary. Writes must
be ``application/json`` POSTs and no CORS headers are sent, so a page on
another origin cannot drive the lights through a visitor's browser.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Optional

from . import openrgb
from .service import LightService, LightsError

log = logging.getLogger("lights.web")


def snapshot(service: LightService) -> dict:
    return {
        "lights": [
            {"name": d.name, "modes": d.protocol != openrgb.PROTOCOL_NAME} for d in service.devices
        ],
        "status": service.status,
    }


async def handle_web(
    reader: asyncio.StreamReader, writer: asyncio.StreamWriter, service: Optional[LightService]
) -> None:
    # Imported here: mcp imports this module, and the helpers live there.
    from .mcp import read_request, send

    try:
        try:
            async with asyncio.timeout(5):
                request = await read_request(reader)
        except OverflowError:
            await send(writer, 413, b'{"error":"payload too large"}')
            return
        except (TimeoutError, asyncio.IncompleteReadError, ConnectionError):
            return
        if request is None:
            return
        method, target, headers, body = request
        path = target.split("?", 1)[0]
        if path == "/" and method == "GET":
            await send(writer, 200, PAGE.encode(), "text/html; charset=utf-8")
            return
        if path == "/healthz" and method == "GET":
            await send(writer, 200, json.dumps({"status": "ok", "enabled": service is not None}).encode())
            return
        if path not in {"/api/lights", "/api/set"}:
            await send(writer, 404, b'{"error":"not found"}')
            return
        if service is None:
            await send(writer, 503, b'{"error":"lights integration disabled"}')
            return
        if path == "/api/lights":
            if method != "GET":
                await send(writer, 405, b'{"error":"method not allowed"}')
                return
            await send(writer, 200, json.dumps(snapshot(service)).encode())
            return
        if method != "POST":
            await send(writer, 405, b'{"error":"method not allowed"}')
            return
        if headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            await send(writer, 415, b'{"error":"application/json required"}')
            return
        try:
            args = json.loads(body or b"null")
        except json.JSONDecodeError:
            await send(writer, 400, b'{"error":"invalid JSON"}')
            return
        if not isinstance(args, dict):
            await send(writer, 400, b'{"error":"invalid request"}')
            return
        device, operation, value = args.get("device", ""), args.get("operation"), args.get("value")
        if not all(isinstance(v, str) for v in (device, operation, value)):
            await send(writer, 400, b'{"error":"device, operation and value must be strings"}')
            return
        try:
            text = await service.apply(device, operation, value)
            ok = True
        except LightsError as exc:
            text, ok = str(exc), False
        await send(writer, 200, json.dumps({"ok": ok, "text": text, "status": service.status}).encode())
    except Exception:  # noqa: BLE001 - one bad connection must not stop the server
        log.exception("lights: web request failed")
        try:
            await send(writer, 500, b'{"error":"internal error"}')
        except Exception:  # noqa: BLE001
            pass
    finally:
        writer.close()


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>Lights</title>
<style>
:root{--bg:#f6f6f5;--card:#fff;--fg:#151515;--mute:#6b6b6b;--line:#e3e3e1;--btn:#efefed;--ok:#1d7a3e;--bad:#b3261e}
@media (prefers-color-scheme:dark){:root{--bg:#111;--card:#1b1b1b;--fg:#eee;--mute:#999;--line:#2c2c2c;--btn:#262626;--ok:#5fcf86;--bad:#ff8a80}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,-apple-system,sans-serif}
main{max-width:560px;margin:0 auto;padding:20px 16px 40px}
h1{font-size:20px;margin:0 0 4px}
#status{color:var(--mute);font-size:13px;min-height:1.4em;margin-bottom:16px}
#status.ok{color:var(--ok)}#status.bad{color:var(--bad)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:12px}
.card h2{font-size:15px;margin:0 0 10px;display:flex;justify-content:space-between}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px}
button{font:inherit;border:1px solid var(--line);background:var(--btn);color:var(--fg);border-radius:8px;padding:8px 14px;cursor:pointer}
button:active{transform:translateY(1px)}
button:disabled{opacity:.5}
input[type=color]{width:44px;height:36px;border:1px solid var(--line);border-radius:8px;background:none;padding:2px}
input[type=range]{flex:1;min-width:120px}
.swatch{width:28px;height:28px;padding:0;border-radius:50%}
label{color:var(--mute);font-size:13px}
</style>
</head>
<body>
<main>
<h1>Lights</h1>
<div id="status">Loading…</div>
<div id="list"></div>
</main>
<template id="card">
<section class="card">
<h2><span class="name"></span></h2>
<div class="row">
<button data-op="power" data-v="on">On</button>
<button data-op="power" data-v="off">Off</button>
<input type="color" value="#ffffff" aria-label="Colour">
<button class="swatch" data-op="color" data-v="#ff0000" style="background:#ff0000" aria-label="Red"></button>
<button class="swatch" data-op="color" data-v="#00ff00" style="background:#00ff00" aria-label="Green"></button>
<button class="swatch" data-op="color" data-v="#0000ff" style="background:#0000ff" aria-label="Blue"></button>
<button class="swatch" data-op="color" data-v="#ffffff" style="background:#ffffff" aria-label="White"></button>
</div>
<div class="row"><label>Brightness</label><input type="range" min="0" max="100" value="100" aria-label="Brightness"></div>
<div class="row modes">
<button data-op="mode" data-v="rainbow">Rainbow</button>
<button data-op="mode" data-v="pulse">Pulse</button>
<button data-op="mode" data-v="strobe">Strobe</button>
</div>
</section>
</template>
<script>
const statusEl=document.getElementById('status');
function show(text,cls){statusEl.textContent=text;statusEl.className=cls||''}
async function send(device,operation,value,card){
  const buttons=card.querySelectorAll('button');buttons.forEach(b=>b.disabled=true);
  show('Sending…');
  try{
    const r=await fetch('/api/set',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({device,operation,value})});
    const j=await r.json();
    show(j.text||j.error||'Unexpected response',j.ok?'ok':'bad');
  }catch(e){show('Request failed: '+e,'bad')}
  finally{buttons.forEach(b=>b.disabled=false)}
}
function addCard(name,device,modes){
  const card=document.getElementById('card').content.firstElementChild.cloneNode(true);
  card.querySelector('.name').textContent=name;
  if(!modes)card.querySelector('.modes').remove();
  card.querySelectorAll('button[data-op]').forEach(b=>b.onclick=()=>send(device,b.dataset.op,b.dataset.v,card));
  card.querySelector('input[type=color]').onchange=e=>send(device,'color',e.target.value,card);
  card.querySelector('input[type=range]').onchange=e=>send(device,'brightness',e.target.value,card);
  document.getElementById('list').append(card);
}
fetch('/api/lights').then(r=>r.json()).then(j=>{
  if(!j.lights){show(j.error||'Lights unavailable','bad');return}
  if(j.lights.length>1)addCard('All lights','',j.lights.some(l=>l.modes)&&j.lights.every(l=>l.modes));
  j.lights.forEach(l=>addCard(l.name,l.name,l.modes));
  show(j.status);
}).catch(e=>show('Could not load lights: '+e,'bad'));
</script>
</body>
</html>
"""
