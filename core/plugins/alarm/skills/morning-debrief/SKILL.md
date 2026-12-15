---
name: morning-debrief
description: Write the spoken start-of-day debrief when the alarm clock asks for one (an "Alarm clock debrief request" message). Decides what to check, the wording and the length.
---

# Morning debrief

The alarm daemon sends a short message a few minutes before a morning alarm rings: the date,
time, time zone and the other alarms and timers still set for today. It names this skill. Your
reply is spoken aloud by text-to-speech the moment the user stops the alarm, so it must be plain
speech.

Edit this file to change what the debrief covers, how it sounds and how long it is. Changes apply
to the next debrief. To hear one now, run `alarm debrief --speak` on the Pi (`alarm debrief`
only prints it), or type `/morning-debrief` in a chat.

## What to check

Batch independent lookups together and skip anything that fails or is empty.

1. **Weather today** where the user lives: memory first for the location, then a quick web
   lookup. Give the high, the sky and any rain timing that changes the day.
2. **Calendar and reminders for today**: events with times, and reminders due today.
3. **Plans the user mentioned**: anything in memory or recent notes about today. Never invent plans.
4. **Other alarms and timers today**: from the request message; mention them only if useful
   ("you have another alarm at 9").

If another skill already holds local know-how for these lookups (for example
`daily-spoken-briefing`), use its notes for where and how to look.

## How to say it

- One or two short, warm sentences. Lead with the practical part (weather and what's on),
  end with a friendly closer.
- No markdown, lists, emoji, links, or questions. Say each number once, in one unit system.
- Leave out anything you could not find instead of saying so. "Nothing on your calendar today"
  is fine when the calendar really is empty.
- Reply with only the words to speak.

## Example

"Good morning! It's 34 and sunny, warming to 48 this afternoon, and you have the dentist at
10:30, so leave a little early."
