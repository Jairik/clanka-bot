---
name: wake-routines
description: "Use when a request combines alarms or timers with the lights or the spoken day brief: sunrise wake-ups, lights when an alarm or timer rings, bedtime routines, or changing what the morning brief says."
version: 1.0.0
author: clanka
license: MIT
platforms: [linux]
metadata:
  hermes:
    tags: [alarm, timer, lights, sunrise, debrief, routine]
---

# Wake routines: alarms, lights and the day brief together

The alarm daemon owns the timing and the lights service owns the light effects. You only set
fields on the alarm; the daemon starts the sunrise, switches the ring scene and restores the
lights by itself. **Never script a light ramp, run `sleep` loops, or schedule your own cron job
or systemd timer for lights or alarms.** That duplicates the daemon, fights it over the lights
and survives after the alarm is gone.

## The pieces

| Piece | Tool | What it does |
| --- | --- | --- |
| Alarm or timer | `timer_start`, `timer_update`, `timer_list`, `timer_dismiss` | Rings on the speaker. Fields below. |
| Sunrise | `sunrise_minutes` on the alarm (clock alarms only, 0-120) | Lights ramp from dim warm red through orange to warm white, ending at ring time. |
| Ring scene | `lights` on the alarm or timer | `pulse`, `rainbow`, `strobe`, `#rrggbb`, `preset:<name>`, or `none`. Shown while it rings. |
| Lights now | `lights_set`, `lights_list` (the `lights` MCP) | Immediate change. A manual change cancels any running sunrise or ring scene. |
| Day brief | `debrief: true` on a morning alarm | Spoken after the alarm is stopped. Its content comes from a Hermes skill (see below). |

Map words to fields: "a 20-minute sunrise" → `sunrise_minutes=20`; "pulsing lights" →
`lights="pulse"`; "flash the lights" → `"strobe"`; "rainbow" → `"rainbow"`; "turn the lights
red" → `"#ff0000"`; a preset name the user saved → `"preset:<Name>"` (check `lights_list` or
ask if unsure).

## Recipes

- **"Wake me at 7 with a 20-minute sunrise and pulsing lights"** → one call:
  `timer_start(when="7:00am", label="wake up", sunrise_minutes=20, lights="pulse")`.
  Repeat back the resolved time, when the sunrise starts (6:40) and the ring scene.
- **Weekday wake-up** → add `repeat="weekdays"`. The sunrise runs before every occurrence.
- **Add lights to an existing alarm** → `timer_list`, then
  `timer_update(id=…, sunrise_minutes=15, lights="rainbow")`. `sunrise_minutes=0` or
  `lights="none"` removes them.
- **"Flash the lights when the pasta timer is done"** → `timer_start(when="10m",
  label="pasta", lights="strobe")`. Timers take a ring scene but never a sunrise.
- **Bedtime** ("goodnight, wake me at 6:30") → set the lights for now with `lights_set` (or the
  user's night preset), then `timer_start(when="6:30am", sunrise_minutes=…)` if they want a
  sunrise. Ask once for the sunrise length if they didn't say; 15-30 minutes is typical.
- **Test the look** ("show me what pulse looks like") → `lights_set(operation="mode",
  value="pulse")`, then put the lights back afterwards. Don't set a throwaway alarm.

## What happens on its own

- Snooze keeps the sunrise light up (warm white). Stopping a sunrise alarm leaves warm white
  on; stopping any other alarm puts the lights back the way the user last set them.
- Disabling, deleting, skipping or moving an alarm cancels or reschedules its sunrise.
- If the lights are unreachable the alarm still rings normally. Don't retry or work around it;
  mention it once if the user asks why the lights didn't change.
- The speaker has priority on the shared Bluetooth radio, so a light may lag a few seconds
  while music plays. That's expected.

## The spoken day brief

The brief after a morning alarm is written by the Hermes skill named in the alarm setting
`debrief_skill` (`alarm config debrief_skill` shows it). To change what it covers, its tone or
its length, **edit that skill** with your skill tools; don't add rules to the alarm or create a
second brief skill. `alarm debrief --speak` on the Pi plays a fresh one to check an edit.

## Pitfalls

- A clock time that has just passed rolls to tomorrow; for anything within ~10 minutes, check
  the resolved time in the tool reply and tell the user.
- `sunrise_minutes` on a timer is rejected. Use a clock time for a sunrise.
- Don't turn the lights off "to reset" before or after a test; the daemon restores them.
