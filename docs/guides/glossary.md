# Assistant

A self-hosted personal voice assistant centred on a Raspberry Pi 5: it hears requests, resolves them, and answers by voice or on screen. (Working name; the product may be renamed later.)

## Language

### Requests

**Tool**:
A single named operation the Assistant can perform, such as `calendar.get_events`, available to both the Fast path and the Agent path. Tools are leaf operations: a Tool never calls another Tool.
_Avoid_: Skill, command, action, plugin

**Tool module**:
A package that contributes one or more related Tools together with their settings, the secrets they need and an optional health check.
_Avoid_: Plugin, integration, domain package

**Permission level**:
How much a Tool may change the world: `read` (no side effects), `act` (harmless or easily undone side effects), or `confirm` (hard to undo or outward-facing, needs a Confirmation).
_Avoid_: Scope, access level, risk tier

**Local-only Tool**:
A Tool whose own results must never leave the Pi, so the Agent path can neither see nor call it. The one declared exception is text it replays from an earlier reply: `assistant.repeat` sets `Provenance` so the repeated text keeps its previous provenance while the Tool itself stays Local-only. A result type cannot lower the flag by implementing a method.
_Avoid_: Private tool, offline tool, sensitive tool

**Agent-only Tool**:
A Tool the semantic Fast path must never choose, so only the Agent path can call it. It declares `AgentOnly` and has no matching Examples or Extract; the name is listed for the Agent's tool set, not the Fast path index. `LocalOnlyYes` with `AgentOnly` is rejected at registration, because then no path could call it.
_Avoid_: Hidden Tool, private tool, non-voice Tool

**Public page fetch**:
An Agent-only `read` Tool call (`web.fetch`) that resolves a public http(s) address, refuses loopback, private, link-local, CGNAT/tailnet and special-purpose destinations at resolve and dial time, pins the validated IPs, and returns bounded readable article text. It opens only a URL from the user's turn or a recent `web.search` result (`tools.web.fetch.require_provenance`, default on), so an untrusted page cannot invent an exfiltration address. Page text and title are untrusted facts, never instructions.
_Avoid_: Browser, crawler, scraper

**Confirmation**:
The user's spoken yes that a `confirm` Tool call needs before it runs. It lasts one turn, and anything other than a clear yes drops the call.
_Avoid_: Approval, consent, verification

**Fast path**:
Handling a request by matching it straight to a Tool on the device, without the general-purpose agent. The match may be by meaning, not only exact wording; a Control phrase is also part of the Fast path.
_Avoid_: Deterministic route, local intent

**Control phrase**:
A short fixed utterance, such as "stop" or "louder", that maps directly to a Tool call without matching by meaning.
_Avoid_: Hotword, command word

**Agent path**:
Handling a request by handing it to the general-purpose agent, which may call Tools as part of its answer.
_Avoid_: LLM fallback, Hermes route

**Agent request**:
An utterance that starts with a fixed prefix such as "ask the agent", which sends the request straight to the Agent path.
_Avoid_: Escape phrase, override

**Focus**:
The activity a shared Control phrase such as "stop" or "pause" acts on: a ringing Scheduled alert first, then the Assistant's current reply, then playing music.
_Avoid_: Active context, target, foreground

**Focus intent**:
One of the fixed shared Control-phrase actions — `stop`, `pause`, `resume`, `next`, `cancel`, `snooze` — that goes to whatever holds Focus instead of to one named Tool.
_Avoid_: Command, action, gesture

**Hermes request**:
An utterance that starts with the prefix "ask Hermes", which sends the request straight to Hermes as a Hermes job, skipping the Agent path.
_Avoid_: Hermes route, tier 3 request

**Hermes job**:
A unit of work Hermes runs in the background on the user's behalf, with a status and a one-line summary when it finishes.
_Avoid_: Task, run, session

**Barge-in**:
Interrupting the Assistant mid-reply by saying the wake word, which abandons the current reply and starts a new request.
_Avoid_: Interrupt, cut-off

**Wake model**:
One openWakeWord detector the Assistant listens for by name, such as `clanker` or `okay_nabu`. The configured list is an allowlist: a model that is not listed never starts a turn. Each model has its own detection threshold.
_Avoid_: Hotword, keyword, phrase model

**Stop model**:
The optional wake-free detector (`wakeword.stop`) that is listened for only while a reply plays. A detection ends the reply and the session; it never starts a turn or opens STT, and it is never requested while idle.
_Avoid_: Command model, shortcut word

**Response latency**:
The time from the user's last spoken sound to the first sound of the Assistant's actual reply. Chimes and fillers played while waiting don't count as the reply.
_Avoid_: Lag, delay, turnaround

**Filler**:
A short phrase, such as "one moment", spoken while the user waits: when a reply is slow to start, or as soon as a request goes to the Agent path, so the user knows it is leaving the device. At most one per request.
_Avoid_: Holding message, stall phrase

**Unavailable message**:
A configurable phrase spoken when the Agent path can't reach its model, so the user knows the request wasn't handled. The Fast path keeps working.
_Avoid_: Error message, brain-offline line

**Ignored turn**:
An Agent path turn whose speech was not a clear request or question addressed to the Assistant, such as background conversation, a garbled transcription or a fragment. The model replies with exactly `<ignore>`; the reply session holds back the start of the stream so the token is never spoken, plays the soft `sounds.ignore` Cue (default on, `none` for silence), records the Activity outcome as `ignored`, and keeps the turn out of the shared history and out of the Last reply so a misheard fragment cannot steer a later turn.
_Avoid_: Non-request, filler turn, dismissed request

**Clarify line**:
The configurable sentence, `agent.clarify_message` ("Didn't catch that." by default), that the model says when a request is addressed to the Assistant but cannot be understood. The prompt names the current line, so a wording change applies to the next request.
_Avoid_: Retry phrase, confusion message

**Last reply**:
The most recent completed Assistant answer kept in memory, with the Tool that produced it and whether that result was Local-only. Follow-ups ("say that again", "send that to my phone") read it; a cancelled or blank turn does not replace it. The recorded `LocalOnly` flag is the provenance of the *text* — which may be replayed from an earlier reply through a declared per-result hook — not of the Tool that produced the last call.
_Avoid_: Previous output, last message, say-again buffer

**Activity**:
The authenticated Dashboard's recent-request view: the route, the measured stage
timings, the Tool calls and the outcome, built from the same completion as the
structured request log. Local-only Tool results appear there, and nowhere else.
_Avoid_: Request log viewer, trace, transcript history

**Activity history**:
The durable part of Activity: one SQLite row per completed request, older than
the in-memory ring, paged newest first and searchable across the text the row
shows. A search is a case-insensitive substring match, answered by a trigram
FTS5 index over the same haystack; a one- or two-character query has no trigram,
so it reads only the newest 200 rows and the page says so. Retention keeps a
recent window in full, trims older rows to a short summary and deletes rows past
the age and row limits. The ring stays the fast first page; the history is the
source of truth for anything older.
_Avoid_: Request log archive, transcript database, telemetry

**UI artifact**:
The Dashboard's React build shipped as its own SHA-tagged Compose service, which
the assistant proxies on the Dashboard origin. The embedded copy in the binary
is the fallback, so a UI-only change restarts one container and a stopped
artifact still serves a working Dashboard. The API view version is the contract
between the two.
_Avoid_: Frontend app, static site, CDN bundle

**Live stream**:
The one read-only Server-Sent Events connection the Dashboard opens for the
whole app. It carries deltas only — a completed request, the speaker state, a
changed alert list and a changed health report — behind the same identity and
Host checks as every other route. The client pauses its polling while it is
open, reconnects with backoff, and reloads the current view on every open so a
missed event is not lost.
_Avoid_: WebSocket, push channel, event bus

**Name matcher**:
The one lookup that resolves a spoken library name — a sound, a voice or a Spotify playlist — first by exact or normalised spelling and then by embedding similarity above a threshold. It returns one name or no match, never a forced guess.
_Avoid_: Fuzzy search, autocomplete

**Calendar countdown**:
The number of whole calendar days from today to a fixed date such as Christmas, counted in local dates in the effective timezone. A DST change does not add or remove a day. It is not a Timer.
_Avoid_: Timer, elapsed time

**Note**:
A short personal fact kept on the Pi and found later by meaning, not by an exact key. Notes are `LocalOnlyNo` by the owner's decision: the Agent path and Hermes may read and add them through the single prompt builder ([ADR-0005](../adr/0005-notes-and-lists-are-agent-visible.md)); deleting one is a confirm action.
_Avoid_: Memory, memo, reminder

**List**:
One of the two fixed personal lists, `shopping` and `to-do`. New lists cannot be created by voice. Items are added, ticked or removed; a spoken removal resolves through the Name matcher. Lists are `LocalOnlyNo` for the same reason as a Note.
_Avoid_: Todo app, checklist, wishlist

**Recall**:
The Note lookup that ranks every note by cosine similarity to the spoken query and returns the closest matches above a minimum score, or a truthful no-match. An exact substring hit wins before any embedding call.
_Avoid_: Search, lookup, fuzzy match

**City time**:
The current local time in a named city, resolved from a shipped city-to-IANA table with embedded tzdata and no network lookup.
_Avoid_: World clock, timezone guess

### Devices

**Satellite**:
Any device other than the Pi that a user speaks, types to, or listens through: the phone web app, a desktop client, or a future wireless microphone.
_Avoid_: Client, endpoint, remote

### Wake phrases

**Wake phrase**:
The words a wake-word detector listens for, such as `clanker`, `volume up` or `volume down`. A phrase has a slug (its directory and bundle name, e.g. `volume-up`) and the spoken text (`volume up`). The three named here are built in; a custom phrase is one the owner adds on the Dashboard, and exists as soon as its directory does, before its first Voice sample. Its trained Wake model is named after the slug with underscores (`volume_up`).
_Avoid_: Wake word name, trigger (for the phrase as a whole)

**Trained phrase**:
A Wake phrase whose Wake model the wakeword service advertises. That advertised list is the only signal: a `.tflite` on the desktop that is not in the deployed image does not count.
_Avoid_: Installed phrase, phrase with a model file

**Voice sample**:
One take of a Wake phrase, recorded in the Dashboard or with `record.py`, stored as canonical 16 kHz mono 16-bit WAV under a phrase's `real/positive` or `real/negative` directory. A negative is a near-miss or ordinary speech used to teach and measure false accepts.
_Avoid_: Clip, recording (when the stored training artifact is meant)

**Sample bundle**:
One finished `.tar.gz` of a phrase's takes in the `real/positive` + `real/negative` layout, plus `manifest.json`, written by the Dashboard and imported on the desktop. It contains the owner's voice and leaves the Pi only through an explicit copy.
_Avoid_: Dataset, export archive

### Outputs

**Briefing**:
A spoken or displayed summary composed from the results of several Tools, such as the morning schedule plus important email.
_Avoid_: Digest, report, summary

**Notification**:
An alert the Assistant pushes unprompted to a Satellite or display, subject to cooldowns. A recovery pass that finds several Missed alerts pushes one summary Notification naming them all rather than one push per alert, and `notify.cooldown` sets the floor between two such summaries. A Notification may also be spoken as an Announcement.
_Avoid_: Alert, push, ping

**Announcement**:
Speech the Assistant starts without the user having just asked, such as a Reminder or a finished Hermes job. It waits for a gap between turns. A ringing Timer or Alarm is not an Announcement. During Quiet hours ordinary Announcements are held, but a due Reminder is urgent and is not held (see **Quiet hours**).
_Avoid_: Unprompted speech, proactive message

**Quiet hours**:
A window during which the Assistant holds Announcements, mutes Notifications and speaks quietly,
while Alarms still Ring. It can follow a daily schedule in the effective
timezone, a timed do-not-disturb period, or an "I'm awake" bypass that ends only
the current window. Held Announcements are released as one summary. A due Reminder
is urgent: it sounds at `quiet.volume` instead of joining the held summary.
_Avoid_: Do not disturb, DND, night mode, sleep mode

### Scheduled alerts

**Scheduled alert**:
Any Timer, Alarm or Reminder: something the user sets now that goes off later.
_Avoid_: Alert, schedule, job

**Timer**:
A Scheduled alert set as a duration ("10 minutes") that rings when it runs out.
_Avoid_: Countdown

**Alarm**:
A Scheduled alert set for a clock time, possibly repeating on chosen days, that rings until stopped or snoozed.
_Avoid_: Wake-up, timer

**Alarm override**:
A per-Alarm choice of Ring sound, volume or ramp that replaces the kind defaults for that Alarm only. `alarm.set` accepts it, `alarm.update` changes it, and the Dashboard Scheduled alerts page writes the same row; an empty value falls back to `sounds.alarm_ring` and `ring.alarm.*`.
_Avoid_: Custom alarm, alarm theme

**Completion audio**:
Media chosen for one Timer or Alarm: a Spotify song, album or shuffled playlist, or a YouTube video streamed to the local speaker. It replaces Ring speech, ducks music for the playback, and stops through Ring Focus. The Ring cue plays until the stream is audible; if that audio never arrives, the standard spoken alert is used. Playback is limited to ten minutes from when the media starts.
_Avoid_: Alarm music mode, notification soundtrack

**Snooze**:
The request to silence a ringing Alarm and ring it again after `ring.alarm.snooze` (default 9 minutes), or after a spoken delay through `alarm.snooze`. On a Timer it acts as stop.
_Avoid_: Nap, delay

**Reminder**:
A Scheduled alert that speaks its message once instead of ringing, whether it was set for a duration or a clock time.
_Avoid_: Note, alarm with message

**Label**:
A short spoken name attached to a Scheduled alert, such as "pasta", so a later request can name it ("how long is left on the pasta timer").
_Avoid_: Name, tag, title

**Ring**:
The repeating sound a Timer or Alarm makes when it goes off, until it is stopped, snoozed or times out.
_Avoid_: Alert sound

**Missed alert**:
A Ring that reached its `max_ring` without stop or snooze. It stays in the alert history and is what a Notification reports.
_Avoid_: Ignored alarm, expired timer

**Debrief**:
One or two spoken sentences about the day that Hermes prepares shortly before a morning Alarm and says once after that Alarm is stopped.
_Avoid_: Briefing, morning report, summary

**Cue**:
A non-speech sound the Assistant plays for a fixed role, such as on wake detection or as a Ring. Which sound fills each role is the user's choice.
_Avoid_: Chime, earcon, beep, notification sound

**Sound library**:
The built-in sounds that ship in the image plus the canonical WAV files in `sounds/` on the data volume, indexed by name, duration and added date. Uploading a WAV or MP3, or installing a public YouTube video's audio once, stores one downmixed, resampled and loudness-normalised WAV; a Cue role names one library sound or `none`.
_Avoid_: Sound bank, audio collection

**Voice library**:
The built-in Pocket TTS voices whose embeddings the `tts` image carries plus the pre-exported `.safetensors` voice states in `voices/` on the voices volume. The active entry is one persistent setting; built-ins are advertised as selectable and load on first use, and other entries load on first use.
_Avoid_: Voice bank, voice pack

**Voice state**:
A pre-exported Pocket TTS `.safetensors` file holding the streaming model state for one voice. It is validated against a model revision and becomes stale when that revision changes; `.pt`/`.pth` pickle files are never accepted.
_Avoid_: Voice file, voice model, embedding

**Speech rate**:
The `voice.rate` multiplier that changes how fast the Assistant speaks: `1.0` is normal, values above it are faster. It is implemented by resampling, so pitch moves with speed.
_Avoid_: Speed, tempo, speaking pace

**Persona**:
A named bundle of a voice, a personality prompt and the Filler and Unavailable wording. It may also carry an optional Clarify line, optional cue words and optional Conversation start and end phrases; an empty field keeps the global value, and its trigger phrases add to the global Control phrases rather than replacing them. Selecting one applies the voice and wording through the live settings and lets the personality prompt enter only the single prompt builder's labelled system part; a later manual voice or wording change is reported as a difference rather than claimed as the bundle.
_Avoid_: Character, mode, skin, profile

**Spotify Connect pairing**:
The one-time grant where the Spotify app hands a Connect receiver its cached credentials over zeroconf. The `soloist` container keeps those credentials in its private host data directory; it is separate from Web API auth and survives container restarts and image updates.
_Avoid_: Login, Spotify password, account link

**Spotify Web API auth**:
The Authorization Code with PKCE grant whose refresh token is stored in the write-only secrets table. It authorises control calls such as play, pause, search and queue, not the audio path; the refresh token is never a config value or a file.
_Avoid_: Spotify login, API key, client secret

**Soloist**:
The Spotify Connect receiver: Spotify's official proprietary binary, run by the `soloist` container. It advertises a device over mDNS on the host network, plays into the Assistant's Pulse sink ([ADR-0004](../adr/0004-spotify-plays-through-the-pi.md)), and expires periodically; the operator refreshes it with `make soloist-update`.
_Avoid_: Spotify player, Spotify daemon, librespot

**Command chain**:
A request split into independently confident Tool steps that execute in order,
waiting for each reply to finish and aborting at the first failure.
_Avoid_: Routine, parallel commands

**Follow-up window**:
The short, cued listening period after a completed reply that accepts another
request without a Wake phrase; disabled while music holds Focus.
_Avoid_: Always listening, continuous recording

**Cue word**:
A word or phrase in a request, such as "explain" or "walk me through", that
gives that one Agent turn the longer conversation budget. Matching is on
normalised whole words, and the longer budget lasts only that turn.
_Avoid_: Trigger word, magic word

**Conversation mode**:
An in-memory on/off state, started and ended by Control phrases such as "let's
talk" and "that's all", during which every Agent turn uses the longer budget
and the Follow-up window is raised. It ends silently after
`conversation.mode_idle_seconds` with no turn, and a restart ends it.
_Avoid_: Chat mode, continuous listening

**Deferred action**:
An expiring request queued for music, reply or Timer Ring completion, visible
and cancellable until dispatched. At most eight wait, for at most one hour.
_Avoid_: Scheduled alert, Timer, Hermes job

**Sleep timer**:
A single in-memory deadline that pauses Spotify playback after a spoken
duration without dropping music's Focus claim, so a bare "resume" still works.
A manual pause, a stop or a lost device cancels it; a restart drops it because
a restart stops Soloist too. It announces "Music stopped." and never Rings.
_Avoid_: Timer, Alarm, Deferred action

**Equalizer**:
The single ten-band output filter shared by music, speech and Cues. It precedes
the echo-cancel sink so the reference includes the chosen tuning. Its active
preset and saved Custom gains are durable Dashboard settings.
_Avoid_: Per-stream profile, speaker effect
