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
from . import presets as preset_lib
from .presets import PresetStore
from .service import LightService, LightsError

log = logging.getLogger("lights.web")


def snapshot(service: LightService, store: PresetStore) -> dict:
    return {
        "lights": [
            {"name": d.name, "modes": d.protocol != openrgb.PROTOCOL_NAME} for d in service.devices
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
h2{font-size:15px;margin:0 0 10px}
#status{color:var(--mute);font-size:13px;min-height:1.4em;margin-bottom:16px}
#status.ok{color:var(--ok)}#status.bad{color:var(--bad)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px;margin-bottom:12px}
.head{display:flex;justify-content:space-between;align-items:center;margin-bottom:10px}
.head h2{margin:0}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:8px}
button,select,input[type=text]{font:inherit;border:1px solid var(--line);background:var(--btn);color:var(--fg);border-radius:8px;padding:8px 14px}
button{cursor:pointer}button:active{transform:translateY(1px)}button:disabled{opacity:.5}
.link{background:none;border:none;color:var(--mute);padding:4px 6px;font-size:13px}
input[type=color]{width:44px;height:36px;border:1px solid var(--line);border-radius:8px;background:none;padding:2px}
input[type=range]{flex:1;min-width:120px}
.swatch{width:28px;height:28px;padding:0;border-radius:50%}
label{color:var(--mute);font-size:13px}
.pick label{display:inline-flex;gap:4px;align-items:center;color:var(--fg);font-size:14px;margin-right:6px}
.preset-light{display:flex;gap:6px;align-items:center;flex-wrap:wrap;padding:6px 0;border-top:1px solid var(--line)}
.preset-light .n{min-width:110px;font-size:14px}
.preset-light input[type=range]{min-width:80px}
.hidden{display:none}
</style>
</head>
<body>
<main>
<h1>Lights</h1>
<div id="status">Loading…</div>
<section class="card hidden" id="presets">
<div class="head"><h2>Presets</h2><button class="link" id="edit">Edit</button></div>
<div class="row" id="preset-buttons"></div>
<div id="editor" class="hidden"></div>
</section>
<div id="list"></div>
</main>
<template id="card">
<section class="card">
<div class="head"><h2 class="name"></h2></div>
<div class="row pick hidden"></div>
<div class="row">
<button data-op="power" data-v="on">On</button>
<button data-op="power" data-v="off">Off</button>
<input type="color" value="#ffffff" aria-label="Colour">
<button class="swatch" data-op="color" data-v="#ff0000" style="background:#ff0000" title="Red"></button>
<button class="swatch" data-op="color" data-v="#00ff00" style="background:#00ff00" title="Green"></button>
<button class="swatch" data-op="color" data-v="#0000ff" style="background:#0000ff" title="Blue"></button>
<button class="swatch" data-op="color" data-v="#ffa94d" style="background:#ffa94d" title="Warm white"></button>
<button class="swatch" data-op="color" data-v="#ffffff" style="background:#ffffff" title="White"></button>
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
const $=s=>document.querySelector(s);
const statusEl=$('#status');
let LIGHTS=[],PRESETS=[];
function show(text,cls){statusEl.textContent=text;statusEl.className=cls||''}
async function post(path,body,lock){
  const buttons=lock?lock.querySelectorAll('button'):[];buttons.forEach(b=>b.disabled=true);
  show('Sending…');
  try{
    const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    const j=await r.json();
    show(j.text||j.error||'Unexpected response',j.ok?'ok':'bad');
    return j;
  }catch(e){show('Request failed: '+e,'bad')}
  finally{buttons.forEach(b=>b.disabled=false)}
}
function addCard(name,target,modes){
  const card=$('#card').content.firstElementChild.cloneNode(true);
  card.querySelector('.name').textContent=name;
  let devices=()=>({device:target});
  if(target===null){
    const pick=card.querySelector('.pick');pick.classList.remove('hidden');
    LIGHTS.forEach(l=>{const lab=document.createElement('label');const c=document.createElement('input');c.type='checkbox';c.checked=true;c.value=l.name;lab.append(c,l.name);pick.append(lab)});
    const chosen=()=>[...pick.querySelectorAll('input:checked')].map(c=>c.value);
    devices=op=>({devices:op==='mode'?chosen().filter(n=>LIGHTS.find(l=>l.name===n).modes):chosen()});
  }
  if(!modes)card.querySelector('.modes').remove();
  const send=(op,v)=>{const d=devices(op);if(d.devices&&!d.devices.length){show('Pick at least one light','bad');return}post('/api/set',{...d,operation:op,value:v},card)};
  card.querySelectorAll('button[data-op]').forEach(b=>b.onclick=()=>send(b.dataset.op,b.dataset.v));
  card.querySelector('input[type=color]').onchange=e=>send('color',e.target.value);
  card.querySelector('input[type=range]').onchange=e=>send('brightness',e.target.value);
  $('#list').append(card);
}
function renderPresets(){
  const box=$('#preset-buttons');box.replaceChildren();
  PRESETS.forEach(p=>{const b=document.createElement('button');b.textContent=p.name;b.onclick=()=>post('/api/preset',{name:p.name},$('#presets'));box.append(b)});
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
    const kind=el('select',{});
    [['skip','Leave as is'],['off','Off'],['color','Colour']].concat(l.modes?[['mode','Mode']]:[]).forEach(([v,t])=>kind.append(el('option',{value:v,textContent:t})));
    kind.value=!s?'skip':s.power==='off'?'off':s.mode?'mode':'color';
    const color=el('input',{type:'color',value:(s&&s.color)||'#ffa94d'});
    const bright=el('input',{type:'range',min:0,max:100,value:(s&&s.brightness!=null)?s.brightness:100,title:'Brightness'});
    const mode=el('select',{});['rainbow','pulse','strobe'].forEach(m=>mode.append(el('option',{value:m,textContent:m})));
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
  const save=el('button',{textContent:'Save',onclick:async()=>{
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
}).catch(e=>show('Could not load lights: '+e,'bad'));
</script>
</body>
</html>
"""
