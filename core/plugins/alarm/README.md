# alarm: timers and alarms on the Pi speaker

A Hermes plugin plus a small daemon that rings alarms on the Pi speaker until you
stop them. You can set them by duration or clock time, give them labels, repeat
them, snooze them, and pick your own MP3 for the ring. They stop by voice, chat,
`/alarm`, the `alarm` CLI or a web page. When a morning alarm stops, Hermes
speaks a one- or two-sentence debrief of the day.

Everything runs on the Pi. It plays through the existing PipeWire route
(`pacat`/`paplay` on the shared `/run/clanka-audio/native` socket), with no
cloud service or API key. The only remote part is the debrief, which is one
normal Hermes agent turn on the configured model, guided by the editable
`morning-debrief` Hermes skill.

```mermaid
flowchart LR
  voice["Voice: wake word + 'stop'"] --> hook
  chat["Chat / Webapp"] --> hook["pre_llm_call hook"]
  chat --> tools["timer_* tools, /alarm"]
  cli["alarm CLI, hermes alarm"] --> api
  web["Web page :8445 (tailnet)"] --> api
  hook --> api["alarmd HTTP API 127.0.0.1:8792"]
  tools --> api
  api --> book[("alarms.json")]
  api --> player["player: ffmpeg | pacat"]
  api --> debrief["debrief: Hermes API :8642"]
  debrief --> say["clanka-say"]
  log["agent.log 'wake word: phrase detected'"] -. pause ringing .-> player
```

`alarmd` (`clanka_alarm/daemon.py`, unit `hermes-alarm.service`) owns the
alarms, the clock and the speaker. The plugin, the CLI and the browser are all
HTTP clients, so a chat session ending or Hermes restarting never touches a
pending or ringing alarm. The daemon is standard-library Python 3.11, so it
needs no virtualenv.

## Install on the Pi

As `rbpi`, from `~/clanka-bot`:

```sh
sh core/plugins/alarm/install.sh --first      # later updates: without --first
sudo systemctl restart hermes-voice 'hermes-gateway-*'  # both load plugins (tools) at start; hermes -z goes through the gateway
curl -s 127.0.0.1:8792/api/health             # {"ok": true, ...}
```

`--first` does the following:

- installs `deploy/hermes/hermes-alarm.service` with the same
  `10-clanka-sandbox.conf` drop-in as the gateway (NoNewPrivileges, read-only
  OS, only `/home/hermes` and `/run/clanka-audio` writable);
- runs `hermes plugins enable alarm`;
- publishes the web page with `tailscale serve --bg --https=8445 8792`;
- installs the echo-cancel filter into rbpi's `filter-chain.service`
  (`--aec` redoes only this step).

Every run also builds the stop listener's venv (`plugin-data/alarm/listen-venv`,
pinned `sherpa-onnx`, `sentencepiece`, `numpy`) and downloads the keyword model
(checksum-pinned) when they're missing.

The code lands in `~/.hermes/plugins/alarm/`, and `alarm` is linked into
`~hermes/.local/bin`. `/usr/local/bin/alarm` lets `rbpi` run it as `hermes`.
New tools reach Hermes chats from the next session, and the hook and `/alarm`
work at once.

## Use it

| How | Examples |
| --- | --- |
| Voice / chat | "set a timer for 10 minutes for the pasta", "wake me at 6:45 on weekdays", "wake me at 7 with a 20-minute sunrise and pulsing lights", "how long is left?", "stop", "snooze 5 minutes" |
| `alarm` CLI | `alarm set 7:30am -l "wake up" -r weekdays --sunrise 20 --lights pulse`, `alarm timer 10m pasta`, `alarm`, `alarm stop`, `alarm snooze -m 5`, `alarm skip ID`, `alarm disable ID` |
| Slash | `/alarm`, `/alarm stop`, `/alarm snooze 5`, `/alarm set 6:30am wake up`, `/alarm timer 10 tea` |
| Web | `https://pi.<tailnet>.ts.net:8445`: full-screen Stop/Snooze while ringing, on/off switches, alarm editor, one-tap timers, sounds and uploads, volume, fade-in and fade-out |

Times are local (`America/New_York` on the Pi). A duration needs a unit (`10m`,
`1h30m`, "half an hour"); `alarm timer 10` means minutes. A bare `7:30` means
whichever of 07:30 and 19:30 comes next. Write `7:30am`, `19:30` or
`tomorrow 6:45` to be exact. Repeat rules are `daily`, `weekdays`, `weekends`
or day names (`mon,wed,fri`, `mon-fri`).

Several timers can run and ring at once. One sound plays at a time, from the
alarm that rang first. A bare "stop" stops everything that is ringing. A ring
nobody answers stops after `ring_timeout_minutes` (20) and is logged as
`missed`. If the Pi was down when an alarm was due, the alarm still rings when
the daemon comes back within that window, and is logged as missed after it.
The daemon waits for NTP at boot first.

### Stopping by voice

While an alarm rings, just say **"stop"** ("stop alarm", "alarm off") or
**"snooze"**. No wake word.

```mermaid
flowchart LR
  alarm["alarm sound"] --> speaker["Echo Dot (default sink)"]
  speaker -. monitor = reference .-> aec["WebRTC echo cancel"]
  mic["USB mic"] --> aec --> src["clanka_aec_source"]
  src --> parec --> spot["hearstop.py (sherpa-onnx KWS)"] --> daemon["alarmd: dismiss / snooze"]
```

- **Echo cancellation.** A PipeWire echo-cancel filter
  (`deploy/hermes/60-clanka-aec.conf`, hosted by rbpi's `filter-chain.service`)
  in monitor mode: the alarm plays straight to the default speaker, and the
  filter subtracts that speaker's monitor from the mic at 16 kHz mono, so
  `clanka_aec_source` hears you, not the song. The filter is never in the
  playback path (an earlier echo-cancel sink added latency and xruns that
  distorted songs and were misheard as "stop"). The source never becomes the
  default mic. If it is missing, voice stop turns itself off.
- **The listener.** Only while something rings, `alarmd` runs `parec` on
  `clanka_aec_source` into `hearstop.py`. That is sherpa-onnx's
  open-vocabulary keyword spotter (the engine Hermes offers for wake words),
  run from its own venv so the daemon stays stdlib-only. A heard phrase
  dismisses (with the debrief) or snoozes, and the Pi says "Alarm off." Nothing
  records when nothing rings.
- **Tuning.** `alarm config stop_phrases "stop, stop alarm, alarm off"`,
  `snooze_phrases`, `voice_stop_threshold` (0.15; higher = fewer false stops),
  `voice_stop_boost` (2.0; higher = easier to fire), `voice_stop false` to turn
  it off. On synthesized clips, 0.15 / 2.0 caught every "stop" and "snooze" and
  falsely fired only on "stoplight".

The Hermes route still works too: say the wake word, then "stop". The daemon
follows `wake word: phrase detected` in `agent.log` and freezes the sound for
`voice_pause_seconds` (12), then resumes from the same spot. The plugin's
`pre_llm_call` hook then handles the short "stop" or "snooze" with no model call.

### Your own sounds

Drop audio files (mp3, wav, ogg, opus, flac, m4a, aac) into
`/home/hermes/.hermes/plugin-data/alarm/sounds/`. The file name is the sound
name. You can also add one with any of:

```sh
alarm sounds add ~/Music/rooster.mp3            # upload from wherever the CLI runs
alarm sounds add https://example.com/bell.mp3 --name bell
alarm sounds default rooster                    # every alarm without its own sound
alarm set 6:30am -s bell                        # one alarm with its own sound
alarm sounds test bell                          # play once
```

Hermes can do the same with `timer_sounds` ("download this mp3 as my alarm
sound"). Imports are checked first:

- the file must be a known audio type and decode with ffprobe;
- it can be at most 60 MB and 15 minutes long;
- downloads must be http(s) and can't target loopback or link-local addresses.

The built-ins `beep`, `chime` and `pulse` are generated on first use. A custom
sound that fails to play three times in a row falls back to `beep`.

### The debrief

A clock alarm set between 04:00 and 12:00 gets `debrief: true` by default;
change this with `--no-debrief` or `debrief_alarms`. Three minutes before such
an alarm, the daemon asks Hermes for one agent turn
(`POST /v1/chat/completions` on `127.0.0.1:8642` with `API_SERVER_KEY` from
`~/.hermes/.env`; if that fails, `hermes -z ... --skills <debrief_skill>`). The daemon
sends only facts: the date, time, zone and the other alarms and timers today.
It tells Hermes to load the **`morning-debrief` skill**, which decides what to
check, the wording and the length. The answer is cached.

#### Edit the debrief

The skill lives in Hermes, at
`/home/hermes/.hermes/skills/productivity/morning-debrief/SKILL.md`.
`install.sh` seeds it once from `skills/morning-debrief/SKILL.md` and never
overwrites it. Change it any of these ways:

- **Ask Hermes** (voice or chat): "show me the morning-debrief skill", "edit
  the morning-debrief skill to also tell me my first meeting", "make the
  morning debrief shorter". Hermes patches the file with its skill tools.
- **Try it in a chat**: `/morning-debrief` runs the skill on demand.
- **Edit the file** on the Pi: `sudo -u hermes nano` that path.
- **Hear the result**: `alarm debrief` prints the next debrief (`--speak`
  plays it).

The edit applies to the next debrief; nothing restarts. To use another skill,
set `alarm config debrief_skill NAME` (any skill under `~/.hermes/skills`; for
example your own `daily-spoken-briefing`). The prompt never includes alarm labels:
any tailnet peer can write a label, and the debrief turn has tools.

When you stop the alarm, the debrief is spoken exactly once:

- If the agent stopped it with the `timer_dismiss` tool, the tool returns the
  text and Hermes says it as its reply.
- Every other way (voice hook, web, CLI) speaks it about 2.5 s later with
  `clanka-say`.

If Hermes doesn't answer, you hear a local fallback instead, such as "Good
morning. It's 7:30 AM on Tuesday, December 15." To preview it, run
`alarm debrief` (add `--speak` to hear it).

### Lights

Alarms can show a light scene when they ring and ramp a sunrise before a clock
alarm. **alarmd decides when, the lights service decides how**: `alarmd` talks
to the lights service on the existing MCP listener (`127.0.0.1:8790` by
default) using the bearer token from `<HERMES_HOME>/.env` named by
`lights_token_env`. The token is only sent in the `Authorization` header; it is
never logged, stored, or returned by the alarm API.

A single background worker reconciles the desired effect per alarm; no HTTP
call runs under the daemon lock or on the ring path. Each alarm has an owner
key `alarm-<id>`:

- **Ringing:** its ring scene (`pulse`, `rainbow`, `strobe`, `#rrggbb` or
  `preset:<name>`), else `sunrise-end` if it had a sunrise, else none.
- **Snoozed:** `sunrise-end` if it has a sunrise (the lights stay up), else
  none.
- **Before a clock alarm:** a sunrise ramp from `occurrence - sunrise_minutes`
  to the due time. The lights service computes progress from the wall clock, so
  a re-PUT after a restart resumes partway.
- Desired changes are `PUT` once, then re-`PUT` every 30 s so a restarted
  lights service resumes. Desired → none sends `DELETE` with a restore:
  after a dismiss or a missed ring, `lights_after` (`""` auto = settle on the
  sunrise's warm white when the alarm had a sunrise, else `baseline`; or `baseline`, `keep`,
  `preset:<name>`); for anything else (disabled, deleted, skipped, moved, a
  snooze without sunrise) it restores `baseline`.
- On daemon start it gets `/v1/effects` and deletes stale `alarm-*` owners
  with `restore=baseline` (alarms deleted while the daemon was down); desired
  sunrises are re-PUT.
- Before an alarm with lights or a sunrise it asks `/v1/prepare` once per
  occurrence (`lights_preconnect_seconds` before the due time, holding the
  links for preconnect + 60 s).

Lights are fail-open: if the lights service is down, slow, `lights_enabled` is
false, or there is no token, alarms ring exactly as before. Errors are caught,
recorded in the status shown on the web page, and logged at most once a minute.
The web page has a **Try** button (`POST /api/lights/test {scene}`) that shows a
scene for 10 seconds and then restores the baseline.

```sh
alarm set 7:00am -l "wake up" -r weekdays --sunrise 20 --lights pulse
alarm edit ID --sunrise 15 --lights rainbow
alarm set 7:00am --lights '#ffb550' --sunrise 10
alarm config alarm_lights rainbow
alarm config sunrise_minutes 20
alarm config lights_after keep
```

Hermes maps "wake me at 7 with a 20-minute sunrise and pulsing lights" to
`sunrise_minutes=20` and `lights="pulse"`. Timers can have a ring scene but
cannot have a sunrise (sunrise is clock-alarm only).

The plugin also seeds the **`wake-routines`** Hermes skill
(`skills/wake-routines/SKILL.md`, installed once into
`~/.hermes/skills/productivity/`). It tells Hermes how the alarm, lights and
day-brief tools fit together: which fields to set for sunrises, ring scenes and
bedtime routines, what the daemon restores on its own, and never to script its
own light ramps or timers. Edit it in Hermes like any other skill.

## Settings

Settings live in `plugin-data/alarm/settings.json`. Change them with
`alarm config KEY VALUE`; the daemon re-reads the file on change.

| Key | Default | What |
| --- | --- | --- |
| `volume` / `start_volume` | 100 / 25 | percent; a ring fades in from start to volume (per alarm: `--volume`, `--from`) |
| `alarm_ramp_seconds` / `timer_ramp_seconds` | 3 / 3 | fade-in length (per alarm: `--ramp`) |
| `fade_out_seconds` / `fade_out_volume` | 1 / 0 | a voice stop or snooze fades out this long, to this percent of the current level, then stops; buttons and the CLI stop at once; `0` s = cut |
| `snooze_minutes` | 9 | |
| `ring_timeout_minutes` | 20 | then stop and log `missed` |
| `voice_pause_seconds` | 12 | pause after the wake word while ringing |
| `announce_label` | true | say "Pasta timer is done." after the first loop |
| `default_sound` | `beep` | |
| `debrief_alarms` / `debrief_timers` | true / false | defaults for new alarms (alarms: mornings only) |
| `debrief_lead_seconds` | 180 | when to prepare the debrief |
| `debrief_skill` | `morning-debrief` | the Hermes skill that writes the debrief (file-only) |
| `debrief_max_chars` | 600 | longer replies are cut at a sentence end (file-only) |
| `debrief_prompt` | see `settings.py` | the facts-only request: `{weekday} {date} {time} {timezone} {others} {skill}`; labels are never sent (any tailnet peer can write one) |
| `lights_enabled` | true | let alarms drive the lights service |
| `lights_url` | `http://127.0.0.1:8790` | lights effects API base URL (file-only) |
| `lights_token_env` | `LIGHTS_MCP_TOKEN` | env var in `<HERMES_HOME>/.env` holding the bearer token (file-only) |
| `alarm_lights` / `timer_lights` | `""` / `""` | default ring scene for new clock alarms / timers (`""` or `none` = no lights) |
| `sunrise_minutes` | 0 | default sunrise ramp length for new clock alarms (0-120) |
| `lights_after` | `""` | after a dismiss/missed ring: `""` auto (warm white after a sunrise, else `baseline`), `baseline`, `keep`, `preset:<name>` |
| `lights_preconnect_seconds` | 30 | connect the BLE lights this long before an alarm (0 = off) |
| `speak_command` | `["clanka-say"]` | text on stdin |
| `sink` / `pulse_server` | default sink / clanka-audio socket | a missing sink falls back to the default |
| `voice_stop`, `stop_phrases`, `snooze_phrases` | on, stop / stop alarm / alarm off, snooze | say it while ringing |
| `voice_stop_threshold` / `voice_stop_boost` | 0.15 / 2.0 | keyword spotter strictness |
| `listen_source` | `clanka_aec_source` | voice stop turns off if it is missing (`""` = the raw default mic, on purpose) |
| `port` | 8792 | loopback HTTP port |

## Operate

```sh
sudo journalctl -u hermes-alarm -f
alarm status                       # what's ringing, next alarm, audio problems
sudo systemctl restart hermes-alarm
```

| Path (under `/home/hermes/.hermes`) | Holds |
| --- | --- |
| `plugins/alarm/` | code (replaced by `install.sh`) |
| `plugin-data/alarm/alarms.json` | alarms and the last 30 events |
| `plugin-data/alarm/sounds/` | your sounds |
| `plugin-data/alarm/settings.json` | settings |

Stopping the unit kills every player process in its cgroup. The player also
starts each `ffmpeg`/`pacat` under `setpriv --pdeathsig KILL`, so the player
processes die with the daemon even outside systemd.

## Develop

```sh
cd core/plugins/alarm && python3 -m pytest -q    # stubs stand in for audio tools; nothing plays
hermes plugins doctor . --ci && hermes plugins validate .
```
