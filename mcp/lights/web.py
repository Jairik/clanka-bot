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
    "/static/hedvig-sans.woff2": ("hedvig-sans.woff2", "font/woff2"),
    "/static/hedvig-serif.woff2": ("hedvig-serif.woff2", "font/woff2"),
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
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<link rel="manifest" href="/manifest.webmanifest">
<link rel="icon" type="image/png" sizes="192x192" href="/static/icon-192.png">
<link rel="icon" type="image/svg+xml" href="/static/icon.svg">
<link rel="apple-touch-icon" sizes="180x180" href="/static/icon-180.png">
<link rel="preload" href="/static/hedvig-serif.woff2" as="font" type="font/woff2" crossorigin>
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-title" content="lights n' shii">
<meta name="theme-color" content="#101112">
<title>lights n' shii</title>
<script>
// Dark unless this browser chose light; set before paint so the page never flashes.
try{if(localStorage.getItem('theme')==='light')document.documentElement.dataset.theme='light'}catch(e){}
</script>
<style>
/* Ledger: the same tokens and furniture as the Alarms page (core/plugins/alarm). */
@font-face{font-family:"Hedvig Letters Sans";src:url("/static/hedvig-sans.woff2") format("woff2");font-display:swap}
@font-face{font-family:"Hedvig Letters Serif";src:url("/static/hedvig-serif.woff2") format("woff2");font-display:swap}
:root{
  color-scheme:light;
  --bg:#ffffff;--fg:#121212;--muted:#6b6b6b;--subtle:#595959;--border:#e6e6e6;
  --quiet:#f6f6f5;--raised:#f9f9f9;--track:#dededc;--ok:#357750;--bad:#b33631;
  --sans:"Hedvig Letters Sans",ui-sans-serif,system-ui,sans-serif;
  --serif:"Hedvig Letters Serif",ui-serif,Georgia,serif;
  --mono:ui-monospace,"SFMono-Regular",Menlo,Consolas,monospace;
}
:root[data-theme=dark]{
  color-scheme:dark;
  --bg:#101112;--fg:#f2f1ed;--muted:#a5a6a8;--subtle:#b6b7b8;--border:#303134;
  --quiet:#161719;--raised:#1b1c1e;--track:#414347;--ok:#80c99c;--bad:#ff8f84;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 var(--sans);font-synthesis:none;-webkit-font-smoothing:antialiased;-webkit-tap-highlight-color:transparent;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
main{max-width:640px;margin:auto;padding:0 max(16px,env(safe-area-inset-right)) calc(40px + env(safe-area-inset-bottom)) max(16px,env(safe-area-inset-left))}
:focus-visible{outline:2px solid var(--fg);outline-offset:2px}
::selection{background:var(--fg);color:var(--bg)}
.hidden,[hidden]{display:none!important}

/* Masthead */
header{position:sticky;top:0;z-index:1;background:var(--bg);display:flex;align-items:center;gap:12px;padding:calc(14px + env(safe-area-inset-top)) 0 14px;border-bottom:1px solid var(--border)}
header img{display:block}
header>div{min-width:0;flex:1}
h1,h2{margin:0;font-weight:400;font-family:var(--serif);letter-spacing:-.025em}
h1{font-size:26px;line-height:1.1}
#status{color:var(--muted);font-size:12px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;cursor:pointer;margin-top:2px}
#status.open{white-space:normal}
#status.ok{color:var(--ok)}#status.bad{color:var(--bad)}
#status.ok:before{content:"\\2713  "}#status.bad:before{content:"\\26A0  "}
.theme{display:flex;gap:2px;padding:2px;border:1px solid var(--border);background:var(--quiet);flex:none}
.theme button{min-height:30px;min-width:0;padding:4px 10px;border:0;background:transparent;color:var(--muted);font-size:12px;font-weight:400}
.theme button[aria-pressed=true]{background:var(--fg);color:var(--bg)}
@media (max-width:640px){header{position:static}}
.lead{display:flex;align-items:baseline;gap:4px 12px;flex-wrap:wrap;margin:26px 0 10px}
.lead h2{font-size:22px}
.lead p{margin:0;color:var(--muted);font-size:12px}

/* Controls */
button,select,input{font:inherit;color:inherit;margin:0;max-width:100%;cursor:pointer;border-radius:0}
button,select,input[type=text]{min-height:40px;min-width:40px;padding:6px 12px;border:1px solid var(--border);background:transparent;font-size:13px}
select,input[type=text]{background:var(--quiet)}
input[type=text]{cursor:text}
input[type=text]::placeholder{color:var(--muted)}
button{white-space:nowrap}
button:hover:enabled{background:var(--raised)}
button:disabled,input:disabled,select:disabled{opacity:.45;cursor:default}
.save,.save:hover:enabled{background:var(--fg)!important;border-color:var(--fg);color:var(--bg)}
.link{border-color:transparent;color:var(--muted);padding-inline:6px}
.link:hover:enabled{color:var(--fg);background:transparent}
.pair{display:flex;flex:none}
.pair button+button{margin-left:-1px}
.pair [data-v=on]{background:var(--fg);border-color:var(--fg);color:var(--bg)}
.pair [data-v=on]:hover:enabled{background:var(--fg);opacity:.88}
[data-op=power]{min-width:52px}
input[type=checkbox]{width:16px;height:16px;min-height:0;accent-color:var(--fg)}
input[type=range]{appearance:none;-webkit-appearance:none;flex:1;min-width:90px;height:32px;background:transparent;--pct:100%}
input[type=range]::-webkit-slider-runnable-track{height:3px;background:linear-gradient(to right,var(--fg) var(--pct),var(--track) var(--pct))}
input[type=range]::-webkit-slider-thumb{-webkit-appearance:none;width:14px;height:14px;border-radius:50%;background:var(--fg);margin-top:-5.5px}
input[type=range]::-moz-range-track{height:3px;background:var(--track)}
input[type=range]::-moz-range-progress{height:3px;background:var(--fg)}
input[type=range]::-moz-range-thumb{width:14px;height:14px;border:0;border-radius:50%;background:var(--fg)}
input[type=color]{width:40px;height:40px;padding:3px;border:1px solid var(--border);background:var(--quiet)}
input[type=color]::-webkit-color-swatch-wrapper{padding:0}
input[type=color]::-webkit-color-swatch{border:0}
input[type=color]::-moz-color-swatch{border:0}
output{min-width:40px;text-align:right;color:var(--muted);font:12px var(--mono)}
label{color:var(--muted);font-size:12px}

/* Ruled rows, numbered like ledger entries */
.list{border-bottom:1px solid var(--border)}
.card{border-top:1px solid var(--border);padding:6px 0}
.head{display:flex;align-items:center;gap:8px;min-height:48px}
.num{width:24px;flex:none;color:var(--muted);font:11px var(--mono)}
.name{display:flex;align-items:center;gap:10px;flex:1;min-width:0;border:0;padding:0;background:none!important;text-align:left;font-size:12px;letter-spacing:.085em;text-transform:uppercase;color:var(--subtle);white-space:normal}
.name:after{content:"";width:7px;height:7px;flex:none;margin-left:2px;border:solid var(--muted);border-width:0 1px 1px 0;transform:rotate(-45deg)}
span.name:after{display:none}
.name[aria-expanded=true]:after{transform:translateY(-2px) rotate(45deg)}
.name[aria-expanded=true]{color:var(--fg)}
.link-state{flex:none;width:14px;height:14px;display:inline-grid;place-items:center;font-size:12px;line-height:1;order:-1}
.link-state.ok:after{content:"";width:7px;height:7px;border-radius:50%;background:var(--ok)}
.link-state.offline:after{content:"";width:7px;height:7px;border-radius:50%;border:1px solid var(--muted)}
.link-state.busy{border:1.5px solid var(--track);border-top-color:var(--fg);border-radius:50%;animation:spin .8s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.link-state.busy{animation-duration:2.4s}}
.controls{padding:2px 0 14px 32px;display:grid;gap:10px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.palette{gap:6px}
.swatch{width:40px;height:40px;padding:0;border:1px solid var(--border)}
.swatch:hover:enabled{outline:1px solid var(--fg);outline-offset:1px}
.modes{gap:0}
.modes button{flex:1;padding-inline:6px}
.modes button+button{margin-left:-1px}
.pick{gap:4px 16px;padding-bottom:4px;border-bottom:1px solid var(--border)}
.pick label{display:flex;align-items:center;gap:7px;min-height:36px;cursor:pointer;color:var(--fg);font-size:13px}
@media (max-width:480px){.controls{padding-left:0}.num{width:18px}}

/* Presets */
#presets .head{min-height:44px}
#preset-buttons{padding:2px 0 14px 32px}
#preset-buttons button{flex:1 1 auto}
#preset-buttons label{font-size:13px}
#editor{padding:0 0 14px 32px}
#editor .card{padding:10px 0;border-top:1px solid var(--border)}
#editor .card .row:first-child input{flex:1}
.preset-light{display:flex;gap:6px;align-items:center;flex-wrap:wrap;margin:8px 0 0}
.preset-light .n{flex:1;min-width:40%;font-size:13px}
@media (max-width:480px){#preset-buttons,#editor{padding-left:0}}
</style>
</head>
<body>
<main>
<header>
<img src="/static/icon.svg" width="36" height="36" alt="">
<div><h1>lights n' shii</h1><div id="status" role="status">Loading…</div></div>
<div class="theme" role="group" aria-label="Appearance"><button type="button" data-mode="dark" aria-pressed="true">Dark</button><button type="button" data-mode="light" aria-pressed="false">Light</button></div>
</header>
<section id="presets" class="hidden">
<div class="lead"><h2>Presets</h2><p>One tap sets several lights at once.</p></div>
<div class="list"><div class="card">
<div class="head"><span class="num">00</span><span class="name" style="color:var(--fg)">Saved scenes</span><button class="link" id="edit">Edit</button></div>
<div class="row" id="preset-buttons"></div>
<div id="editor" class="hidden"></div>
</div></div>
</section>
<div class="lead"><h2>Room lights</h2><p id="lightcount">Bluetooth and PC lights, straight from the Pi.</p></div>
<div class="list" id="list"></div>
</main>
<template id="card">
<section class="card">
<div class="head">
<span class="num"></span>
<button class="name" aria-expanded="true"></button>
<div class="pair"><button data-op="power" data-v="on">On</button><button data-op="power" data-v="off">Off</button></div>
</div>
<div class="controls">
<div class="row pick hidden"></div>
<div class="row"><label>Brightness</label><input type="range" min="0" max="100" value="100" aria-label="Brightness"><output>100%</output></div>
<div class="row palette">
<input type="color" value="#ffffff" aria-label="Colour">
<button class="swatch" data-op="color" data-v="#ff0000" style="background:#ff0000" title="Red"></button>
<button class="swatch" data-op="color" data-v="#00ff00" style="background:#00ff00" title="Green"></button>
<button class="swatch" data-op="color" data-v="#0000ff" style="background:#0000ff" title="Blue"></button>
<button class="swatch" data-op="color" data-v="#ffa94d" style="background:#ffa94d" title="Warm white"></button>
<button class="swatch" data-op="color" data-v="#ffffff" style="background:#ffffff" title="White"></button>
</div>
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
document.querySelectorAll('[data-mode]').forEach(b=>{
  const sync=()=>document.querySelectorAll('[data-mode]').forEach(o=>o.setAttribute('aria-pressed',String(o.dataset.mode===document.documentElement.dataset.theme)));
  b.onclick=()=>{document.documentElement.dataset.theme=b.dataset.mode;try{localStorage.setItem('theme',b.dataset.mode)}catch(e){}sync()};sync();
});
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
  card.querySelector('.num').textContent=String($('#list').children.length+1).padStart(2,'0');
  if(target!==null){const tag=document.createElement('span');tag.className='link-state';tag.dataset.light=name;toggle.prepend(tag)}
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
  const fill=()=>{card.querySelector('output').value=slider.value+'%';slider.style.setProperty('--pct',slider.value+'%')};fill();
  slider.oninput=fill;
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
    const fill=()=>bright.style.setProperty('--pct',bright.value+'%');fill();bright.oninput=fill;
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
  $('#lightcount').textContent=LIGHTS.length+(LIGHTS.length===1?' light':' lights')+' saved on the Pi.';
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
