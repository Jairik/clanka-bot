"""Minimal browser control page for the saved lights.

A second listener next to the MCP endpoint. It serves one static page and a
JSON API over the same ``LightService``, so the web page, Hermes and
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
from pathlib import Path
from typing import Optional

from . import openrgb
from . import presets as preset_lib
from .presets import PresetStore
from .service import LightService, LightsError

log = logging.getLogger("lights.web")


# Only these packaged files are public. Never resolve a request path on disk.
STATIC = Path(__file__).with_name("static")
ASSETS = {
    "/manifest.webmanifest": ("manifest.webmanifest", "application/manifest+json"),
    "/static/icon.svg": ("icon.svg", "image/svg+xml"),
    "/static/icon-180.png": ("icon-180.png", "image/png"),
    "/static/icon-192.png": ("icon-192.png", "image/png"),
    "/static/icon-512.png": ("icon-512.png", "image/png"),
}


async def send_asset(writer: asyncio.StreamWriter, path: str) -> None:
    filename, mime = ASSETS[path]
    data = (STATIC / filename).read_bytes()
    # The shared MCP response helper has no cache header option.
    writer.write((
        f"HTTP/1.1 200 OK\r\nContent-Type: {mime}\r\nContent-Length: {len(data)}\r\n"
        "Cache-Control: public, max-age=86400\r\nConnection: close\r\n\r\n"
    ).encode("ascii"))
    writer.write(data)
    await writer.drain()


def snapshot(service: LightService, store: PresetStore) -> dict:
    return {
        "lights": [
            {
                "name": d.name,
                "modes": d.protocol != openrgb.PROTOCOL_NAME,
                "retrying": d.name in service.pending_names(),
                "link": service.link(d),
            }
            for d in service.devices
        ],
        "status": service.status,
        "presets": store.load(),
        "presetsEnabled": store.enabled,
    }


def strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


async def set_lights(service: LightService, args: dict) -> dict:
    operation, value = args.get("operation"), args.get("value")
    if not isinstance(operation, str) or not isinstance(value, str):
        raise ValueError("operation and value must be strings")
    if "devices" in args:
        if not strings(args["devices"]):
            raise ValueError("devices must be a list of names")
        text = await service.apply_to(service.select_many(args["devices"]), operation, value)
    else:
        device = args.get("device", "")
        if not isinstance(device, str):
            raise ValueError("device must be a string")
        text = await service.apply(device, operation, value)
    # A partial group result ("Done for 2 of 3 lights.") is not a success.
    return {"ok": not text.startswith("Done for"), "text": text}


async def run_preset(service: LightService, store: PresetStore, args: dict) -> dict:
    name = args.get("name")
    preset = next((p for p in store.load() if p["name"] == name), None)
    if preset is None:
        raise LightsError("unknown preset")
    ok, text = await preset_lib.apply(service, preset)
    return {"ok": ok, "text": text}


async def handle_web(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    service: Optional[LightService],
    store: Optional[PresetStore] = None,
) -> None:
    # Imported here: mcp imports this module, and the helpers live there.
    from .mcp import read_request, send

    store = store or PresetStore(None)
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
        if method == "GET" and path in ASSETS:
            await send_asset(writer, path)
            return
        if path == "/" and method == "GET":
            await send(writer, 200, PAGE.encode(), "text/html; charset=utf-8")
            return
        if path == "/healthz" and method == "GET":
            await send(writer, 200, json.dumps({"status": "ok", "enabled": service is not None}).encode())
            return
        posts = {"/api/set", "/api/preset", "/api/presets"}
        if path != "/api/lights" and path not in posts:
            await send(writer, 404, b'{"error":"not found"}')
            return
        if service is None:
            await send(writer, 503, b'{"error":"lights integration disabled"}')
            return
        if path == "/api/lights":
            if method != "GET":
                await send(writer, 405, b'{"error":"method not allowed"}')
                return
            await send(writer, 200, json.dumps(snapshot(service, store)).encode())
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
        try:
            if path == "/api/presets":
                result = {"ok": True, "presets": store.save(args), "text": "Presets saved."}
            elif not isinstance(args, dict):
                raise ValueError("invalid request")
            elif path == "/api/set":
                result = await set_lights(service, args)
            else:
                result = await run_preset(service, store, args)
        except ValueError as exc:
            await send(writer, 400, json.dumps({"error": str(exc)}).encode())
            return
        except LightsError as exc:
            result = {"ok": False, "text": str(exc)}
        result["status"] = service.status
        await send(writer, 200, json.dumps(result).encode())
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
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png">
<link rel="icon" type="image/svg+xml" href="/static/icon.svg">
<link rel="apple-touch-icon" sizes="180x180" href="/static/icon-180.png">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="lights n' shii">
<meta name="theme-color" media="(prefers-color-scheme: light)" content="#f4f4f8">
<meta name="theme-color" media="(prefers-color-scheme: dark)" content="#15151e">
<meta name="color-scheme" content="light dark">
<title>lights n' shii</title>
<style>
/* Keep the page chrome quiet around the colour controls. */
:root{--bg:#f4f4f8;--card:#fff;--fg:#222135;--mute:#606077;--line:#dfdfe8;--btn:#eeeef5;--ok:#137048;--bad:#b12931}
@media (prefers-color-scheme:dark){
  :root{--bg:#15151e;--card:#22222e;--fg:#f5f4ff;--mute:#b9b8cb;--line:#393948;--btn:#353544;--ok:#75e4ac;--bad:#ff969b}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:16px/1.35 system-ui,sans-serif;accent-color:var(--fg);overflow-wrap:anywhere}
main{max-width:560px;margin:auto;padding:0 max(12px,env(safe-area-inset-right)) calc(28px + env(safe-area-inset-bottom)) max(12px,env(safe-area-inset-left))}
header{position:sticky;top:0;z-index:1;background:var(--bg);padding:calc(14px + env(safe-area-inset-top)) 3px 14px;display:flex;align-items:center;gap:12px}
header img{border-radius:13px}
h1,h2{margin:0;letter-spacing:-.03em;font-size:18px}
h1{font-size:25px}
#status,label{color:var(--mute);font-size:14px}
#status{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer}
#status.open{white-space:normal}
header>div{min-width:0;flex:1}
#status.ok{color:var(--ok)}#status.bad{color:var(--bad)}
#status.ok:before{content:"✓ "}#status.bad:before{content:"⚠ "}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:10px 14px;margin-bottom:10px}
.head,.row,.preset-light,.pick label{display:flex;gap:6px;align-items:center}
.head{justify-content:space-between}
.row,.preset-light{flex-wrap:wrap;margin:6px 0}
button,select,input{font:inherit;color:inherit;min-height:44px;margin:0;min-width:44px;max-width:100%;cursor:pointer}
button,select,input[type=text]{border:0;background:var(--btn);border-radius:10px;padding:6px 12px}
button{font-weight:600;font-size:15px}
button:active{transform:translateY(1px)}button:disabled,input:disabled,select:disabled{opacity:.5}
.link,.name{background:none;padding:0}
.link-state{flex:none;width:16px;height:16px;display:inline-grid;place-items:center;font-size:15px;font-weight:700;line-height:1}
.link-state.ok{color:var(--ok)}.link-state.ok:after{content:"✓"}
.link-state.offline{color:var(--mute)}.link-state.offline:after{content:"○"}
.link-state.busy{border:2px solid var(--line);border-top-color:var(--fg);border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.link-state.busy{animation-duration:2.4s}}
@media (max-width:640px){header{position:static}}
.link{color:var(--mute)}
.name{display:flex;align-items:center;gap:12px;font-size:18px;text-align:left;flex:1;letter-spacing:-.02em}
.name:before{content:"";width:7px;height:7px;flex:none;border:solid var(--mute);border-width:0 2px 2px 0;transform:rotate(-45deg)}
.name[aria-expanded=true]:before{transform:rotate(45deg)}
[data-op=power]{width:58px}
[data-v=on],.save{background:var(--fg);color:var(--card)}
.pick{column-gap:16px;row-gap:0;border-top:1px solid var(--line);padding-top:4px}
.pick label{min-height:44px;min-width:44px;cursor:pointer;color:inherit}
input[type=checkbox]{min-width:20px;min-height:20px}
.palette{justify-content:space-between;gap:0}
input[type=color]{width:44px;border:0;border-radius:50%;background:conic-gradient(red,gold,lime,turquoise,blue,magenta,red);padding:5px;overflow:hidden}
input[type=color]::-webkit-color-swatch-wrapper{padding:0}
input[type=color]::-webkit-color-swatch{border:2px solid var(--card);border-radius:50%}
.swatch{width:44px;border-radius:50%;padding:0;border:5px solid var(--card);box-shadow:inset 0 0 0 1px #0002}
input[type=range],input[type=text],.modes button,#preset-buttons button,.preset-light .n{flex:1}
.modes button{padding-inline:4px}
input[type=text]{cursor:text}
output{min-width:44px;text-align:right;font-size:14px;font-variant-numeric:tabular-nums}
#editor .card{border-width:1px 0 0;border-radius:0;padding:6px 0}
.preset-light{border-top:1px solid var(--line);padding-top:6px}
.preset-light .n{min-width:40%;font-size:15px}
.preset-light input[type=range]{min-width:90px}
.hidden{display:none}
</style>
</head>
<body>
<main>
<header>
<img src="/static/icon.svg" width="50" height="50" alt="">
<div><h1>lights n' shii</h1><div id="status" role="status">Loading…</div></div>
</header>
<section class="card hidden" id="presets">
<div class="head"><h2>Presets</h2><button class="link" id="edit">Edit</button></div>
<div class="row" id="preset-buttons"></div>
<div id="editor" class="hidden"></div>
</section>
<div id="list"></div>
</main>
<template id="card">
<section class="card">
<div class="head">
<button class="name" aria-expanded="true"></button>
<button data-op="power" data-v="on">On</button>
<button data-op="power" data-v="off">Off</button>
</div>
<div class="controls">
<div class="row pick hidden"></div>
<div class="row palette">
<input type="color" value="#ffffff" aria-label="Colour">
<button class="swatch" data-op="color" data-v="#ff0000" style="background:#ff0000" title="Red"></button>
<button class="swatch" data-op="color" data-v="#00ff00" style="background:#00ff00" title="Green"></button>
<button class="swatch" data-op="color" data-v="#0000ff" style="background:#0000ff" title="Blue"></button>
<button class="swatch" data-op="color" data-v="#ffa94d" style="background:#ffa94d" title="Warm white"></button>
<button class="swatch" data-op="color" data-v="#ffffff" style="background:#ffffff" title="White"></button>
</div>
<div class="row"><label>Brightness</label><input type="range" min="0" max="100" value="100" aria-label="Brightness"><output>100%</output></div>
<div class="row modes">
<button data-op="mode" data-v="rainbow">Rainbow</button>
<button data-op="mode" data-v="pulse">Pulse</button>
<button data-op="mode" data-v="strobe">Strobe</button>
</div>
</div>
</section>
</template>
<script>
const $=s=>document.querySelector(s);
const statusEl=$('#status');
let LIGHTS=[],PRESETS=[];const BUSY=new Set();
function show(text,cls){statusEl.textContent=text;statusEl.title=text;statusEl.className=cls||''}
// The status is one truncated line; tap it to read the whole message.
statusEl.onclick=()=>statusEl.classList.toggle('open');
async function post(path,body,lock,names){
  const fields=lock.querySelectorAll('button,input,select');fields.forEach(b=>b.disabled=true);
  (names||[]).forEach(n=>BUSY.add(n));paint();
  show('Sending…');
  try{
    const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json();
    show(j.text||j.error||'Unexpected response',j.ok?'ok':'bad');
    return j;
  }catch(e){show('Request failed: '+e,'bad')}
  finally{fields.forEach(b=>b.disabled=false);(names||[]).forEach(n=>BUSY.delete(n));refresh()}
}
function addCard(name,target,modes){
  const card=$('#card').content.firstElementChild.cloneNode(true);
  // Keep power available even when the other controls are folded.
  const toggle=card.querySelector('.name'),controls=card.querySelector('.controls');
  toggle.textContent=name;
  if(target!==null){const tag=document.createElement('span');tag.className='link-state';tag.dataset.light=name;toggle.append(tag)}
  card.setAttribute('aria-label',name);
  function expand(open){
    toggle.setAttribute('aria-expanded',String(open));
    controls.hidden=!open;
  }
  expand(target===null||LIGHTS.length===1);
  toggle.onclick=()=>expand(controls.hidden);
  let devices=()=>({device:target});
  if(target===null){
    const pick=card.querySelector('.pick');pick.classList.remove('hidden');
    LIGHTS.forEach(l=>{const lab=document.createElement('label');const c=document.createElement('input');c.type='checkbox';c.checked=true;c.value=l.name;lab.append(c,l.name);pick.append(lab)});
    const chosen=()=>[...pick.querySelectorAll('input:checked')].map(c=>c.value);
    devices=op=>({devices:op==='mode'?chosen().filter(n=>LIGHTS.find(l=>l.name===n).modes):chosen()});
  }
  if(!modes)card.querySelector('.modes').remove();
  const send=(op,v)=>{const d=devices(op);if(d.devices&&!d.devices.length){show('Pick at least one light','bad');return}post('/api/set',{...d,operation:op,value:v},card,d.devices||[target])};
  card.querySelectorAll('button[data-op]').forEach(b=>b.onclick=()=>send(b.dataset.op,b.dataset.v));
  card.querySelector('input[type=color]').onchange=e=>send('color',e.target.value);
  const slider=card.querySelector('input[type=range]');
  slider.oninput=()=>card.querySelector('output').value=slider.value+'%';
  slider.onchange=e=>send('brightness',e.target.value);
  $('#list').append(card);
}
function renderPresets(){
  const box=$('#preset-buttons');box.replaceChildren();
  PRESETS.forEach(p=>{const b=document.createElement('button');b.textContent=p.name;b.onclick=()=>post('/api/preset',{name:p.name},$('#presets'),Object.keys(p.lights));box.append(b)});
  if(!PRESETS.length){const l=document.createElement('label');l.textContent='No presets yet. Use Edit to add one.';box.append(l)}
}
function el(tag,props,...kids){const e=Object.assign(document.createElement(tag),props||{});e.append(...kids);return e}
function presetForm(p){
  const box=el('div',{className:'card'});
  const name=el('input',{type:'text',value:p.name,placeholder:'Preset name',maxLength:40});
  const del=el('button',{className:'link',textContent:'Delete',onclick:()=>box.remove()});
  box.append(el('div',{className:'row'},name,del));
  LIGHTS.forEach(l=>{
    const s=p.lights[l.name]||null;
    const kind=el('select',{ariaLabel:l.name+' action'});
    [['skip','Leave as is'],['off','Off'],['color','Colour']].concat(l.modes?[['mode','Mode']]:[]).forEach(([v,t])=>kind.append(el('option',{value:v,textContent:t})));
    kind.value=!s?'skip':s.power==='off'?'off':s.mode?'mode':'color';
    const color=el('input',{type:'color',ariaLabel:l.name+' colour',value:(s&&s.color)||'#ffa94d'});
    const bright=el('input',{type:'range',min:0,max:100,value:(s&&s.brightness!=null)?s.brightness:100,title:'Brightness'});
    const mode=el('select',{ariaLabel:l.name+' mode'});['rainbow','pulse','strobe'].forEach(m=>mode.append(el('option',{value:m,textContent:m})));
    if(s&&s.mode)mode.value=s.mode;
    const sync=()=>{color.classList.toggle('hidden',kind.value!=='color');bright.classList.toggle('hidden',kind.value!=='color');mode.classList.toggle('hidden',kind.value!=='mode')};
    kind.onchange=sync;sync();
    const row=el('div',{className:'preset-light'},el('span',{className:'n',textContent:l.name}),kind,color,bright,mode);
    row.read=()=>kind.value==='skip'?null:kind.value==='off'?{power:'off'}:kind.value==='mode'?{mode:mode.value}:{color:color.value,brightness:+bright.value};
    row.light=l.name;box.append(row);
  });
  box.read=()=>{const lights={};box.querySelectorAll('.preset-light').forEach(r=>{const v=r.read();if(v)lights[r.light]=v});return{name:name.value.trim(),lights}};
  return box;
}
function openEditor(){
  const ed=$('#editor');ed.replaceChildren();
  const forms=el('div');PRESETS.forEach(p=>forms.append(presetForm(p)));
  const add=el('button',{textContent:'Add preset',onclick:()=>forms.append(presetForm({name:'',lights:{}}))});
  const save=el('button',{className:'save',textContent:'Save',onclick:async()=>{
    const j=await post('/api/presets',[...forms.children].map(f=>f.read()),ed);
    if(j&&j.ok){PRESETS=j.presets;renderPresets();closeEditor()}
  }});
  const cancel=el('button',{className:'link',textContent:'Cancel',onclick:closeEditor});
  ed.append(forms,el('div',{className:'row'},add,save,cancel));
  ed.classList.remove('hidden');$('#edit').classList.add('hidden');
}
function closeEditor(){$('#editor').classList.add('hidden');$('#edit').classList.remove('hidden')}
$('#edit').onclick=openEditor;
fetch('/api/lights').then(r=>r.json()).then(j=>{
  if(!j.lights){show(j.error||'Lights unavailable','bad');return}
  LIGHTS=j.lights;PRESETS=j.presets||[];
  if(j.presetsEnabled){$('#presets').classList.remove('hidden');renderPresets()}
  if(LIGHTS.length>1)addCard('All lights',null,LIGHTS.some(l=>l.modes));
  LIGHTS.forEach(l=>addCard(l.name,l.name,l.modes));
  show(j.status);
  paint();
  // Background retries and reconnects finish on their own; refresh quietly.
  setInterval(refresh,4000);
}).catch(e=>show('Could not load lights: '+e,'bad'));
function refresh(){fetch('/api/lights').then(r=>r.json()).then(k=>{if(k.lights){LIGHTS=k.lights;paint()}}).catch(()=>{})}
// Spinner while a command is in flight or queued, a check when linked.
function paint(){LIGHTS.forEach(l=>{const t=document.querySelector('.link-state[data-light="'+CSS.escape(l.name)+'"]');if(!t)return;
  const state=BUSY.has(l.name)||l.link==='retrying'?'busy':l.link;
  t.className='link-state '+state;
  const label={busy:l.link==='retrying'?'Retrying':'Sending',ok:'Connected',offline:'Not connected'}[state]||'';
  t.title=label;t.setAttribute('aria-label',label);t.setAttribute('role',label?'img':'presentation')})}
</script>
</body>
</html>
"""
