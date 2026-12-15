# BLE lights (experimental)

## OpenRGB and the TUI

The same service can also drive OpenRGB controllers on the desktop; see
[openrgb.md](openrgb.md). The Arch-side TUI (`scripts/lights-tui.py`) talks to
the Pi over SSH and can list, power, colour, brighten and rename every saved
light without exposing the bearer or BlueZ to the desktop.

## Hermes operator scan and saved devices

The lights MCP service deliberately has no scan tool: a model cannot enumerate
nearby devices. `scripts/lights-scan.py` is the operator-only replacement. It
does one bounded Bleak discovery (1-30 seconds, default 8), prints `NAME`,
`ADDRESS`, `RSSI` and a `SUGGESTED` protocol, then requires an explicit
selection, an explicit `lotus`/`happy` for every chosen device and a final
confirmation before it produces the `CLANKA_LIGHTS_DEVICES` line.

Run it on a development box with Bleak and host BlueZ, or on the Pi through the
existing lights image so Bleak, BlueZ and the host UID match the service:

```sh
# Dev box
python3 scripts/lights-scan.py --scan-only

# Pi (the image already has pinned Bleak and the host BlueZ mount)
docker compose --profile lights run --rm \
  -v "$PWD/scripts/lights-scan.py:/scan.py:ro" \
  --entrypoint python lights /scan.py
```

`SUGGESTED` is a guess from the advertised name (`elk`/`bledom`/`lotus` or
`happy`/`triones`/`ledble`); `unknown` is not a failure. A name is not proof of
the wire format, and the CLI never accepts the suggestion as the choice: type
`lotus` or `happy` for each device, or leave it blank to cancel. Close the
vendor phone app first, because it holds the controller.

Without `--save-to`, a confirmed selection prints the paste-ready line.
On the host, `--confirm --save-to .env` replaces the last device assignment
or appends it. It leaves other lines alone, writes atomically, keeps an
existing file's mode and creates a new one as `0600`. The value is
single-quoted JSON with each `'` written as `\u0027`, so Compose treats `$`
literally and the quote cannot be closed early. The result is validated with
the service's own `parse_devices`, so the 20-device limit, canonical
`AA:BB:CC:DD:EE:FF` addresses, duplicate check and protocol choice match the
running service. A platform identifier such as a macOS UUID is refused before
saving. The container prints the confirmed line for the operator to copy.
Keep the private project file outside the container.

Set `COMPOSE_PROFILES=hermes,lights`, `CLANKA_LIGHTS_ENABLED=true` and a
fresh `LIGHTS_MCP_TOKEN` from 32 random bytes in the private project file.
The legacy assistant and lights cannot own BlueZ together. For a persistent
Hermes voice deployment, also set
`COMPOSE_FILE=docker-compose.yml:docker-compose.voice.yml` and configure
`CLANKA_CORE_API_KEY` and a separate `VOICE_MCP_TOKEN` (at least 16 bytes).
This switches microphone ownership and excludes the legacy dashboard and
embed service. When ready to switch, run the following from the checkout.

```sh
# Release BlueZ before starting the resident service and voice bridge.
docker compose -f docker-compose.yml stop assistant
scripts/deploy.sh --check-audio-owner && scripts/deploy.sh
```

For later changes, run `scripts/deploy.sh` to reload the Compose environment.
Use `lights_list` before a targeted `lights_set`. A successful write only
confirms the GATT transaction.

## Legacy Go dashboard

Disabled by default. The Lights page enables `lights.enabled`, scans,
and saves named devices with a protocol choice into `lights.devices` in the
assistant's existing SQLite settings store. These controllers normally need no
OS-level pairing: close the phone app, scan, select the appropriate protocol and
save. Forget removes only the saved selection; it never unpairs host devices.

Monster Smart Lighting Wi-Fi devices (the Duo+ monitor light bar, RGBIC
strips and bulbs) are not BLE-controlled: their Bluetooth radio only hands
over Wi-Fi credentials during onboarding. They appear on the same Lights page
under **PC / desk lights**, because one page owns every light; see
`docs/monster-lights.md`.

The four `lights.*` Tools accept a saved device name, an address, or `all`. An
omitted device and `all` both mean every light, and for power, brightness and
colour that includes the PC / desk Monster light: the two transports run at the
same time, each under its own budget, so a slow cloud call cannot delay a BLE
write. A mode is Bluetooth-only, and white and scenes stay on `monster.*`. A
command that names the PC light ("pc light", "monitor light", "light bar", in
singular or plural) never reaches a saved controller: it stays with the Monster
Tools. Names resolve through the shared name matcher, so case, punctuation and
mild speech-to-text slips need no exact spelling; an ambiguous name is refused
rather than guessed. `lights.list` returns saved names and protocols (never
addresses) so the Agent can choose a device; it does not list cloud lights,
because they are not saved controllers. Fast path commands fill the device from
the utterance: a saved name selects that light, plural "lights" targets the
whole group, a singular "the light" with one saved controller names that
controller (so it never touches the PC bar), and a singular unnamed light with
several saved controllers stays on the Agent path. A batch shares one
fourteen-second write budget, so the static Tool timeout does not grow with the
device count; a partial failure reports "Done for 2 of 3 lights" and Health
names the controller that did not answer. A group command says which side fell
short ("Light command sent. The PC light did not answer."), and a Monster
account that was never set up is skipped silently. Colours accept #RRGGBB; voice
extraction also knows red, green, blue and white. Modes are rainbow, red pulse
and strobe.

## Protocol references and limits

- Lotus Lantern: [ELK-BLEDOM community commands and characteristic FFF3](https://github.com/dave-code-ruiz/elkbledom/blob/master/custom_components/elkbledom/models.json)
  and [effect IDs](https://github.com/dave-code-ruiz/elkbledom/blob/master/custom_components/elkbledom/definitions.json).
  `lotus` implements the zero-prefix `7e 00 … ef` ELK-BLEDOM variant.
  `bledob` implements the `7e 07` ELK-BLEDOB framing from
  [captured BLEDOB commands](https://github.com/8none1/elk-bledob#bluetooth-le-commands)
  on the same FFF3 characteristic. A matching advertised name alone is no
  guarantee of compatibility; confirm a new controller by watching it.
- HappyLighting: [Triones byte formats, FFD9 and built-in modes](https://github.com/madhead/saberlight/blob/master/protocols/Triones/protocol.md)
  and [Python implementation](https://github.com/DmitriyBukreev/trionesDevice).
  Brightness has no command of its own, so it sends the last colour set on
  that controller scaled by the percentage. Each channel is rounded, and a
  non-zero channel stays at least 1 so 1% is not black. That colour is
  remembered per controller in the settings store (not as a user setting)
  and kept across a restart. With no remembered colour, brightness still
  sends grayscale RGB. Setting a colour or a brightness replaces whatever
  is showing and exits an effect.

A Driver supplies command bytes and a characteristic. The transport is an
embedded Python helper with pinned Bleak, using host BlueZ over D-Bus. The
assistant keeps that process running and sends it one JSON command per line.
Each saved device stays connected for 60 seconds after its last command and
is opened again after a dropped link. A command that hits its deadline closes
that device's client and leaves the process up; if the process exits or stops
speaking JSON, the next command starts a new one. `CLANKA_LIGHTS_BLE_ONESHOT=1`
restores the previous path: one cold `python3` process per command, which
connects, writes, disconnects and retries once. Queueing and one command
together have a fourteen-second deadline, long enough for a cold ELK-BLEDOM
connect; discovery lasts three seconds.
Health reports opt-in and the last transport result for the named controller,
including the helper's reason (for example
`ELK-BLEDOB04: failed to discover services, device disconnected`), never
inferred power or colour. A successful GATT write does not prove the strip
changed. One saved light that stops answering keeps that row red until a later
write succeeds, so "Forget" a controller that is gone and power-cycle one that
the vendor phone app still holds.

Compose mounts only the host system bus socket. No bluetoothd, privileged mode,
HCI reset, adapter power change, pairing removal or speaker configuration change
is introduced. The mount itself is not Bluetooth-scoped: it exposes whatever the
host bus policy allows the assistant UID, and its trust boundary is documented
in [deploy.md](deploy.md#container-privileges-and-the-system-d-bus-grant). The
host must already run BlueZ and allow the configured assistant UID to call
org.bluez (host D-Bus policy may require its bluetooth group). Do not loosen the
whole system bus policy to solve an access failure.

## Owner hardware checks before enabling permanently

- Confirm the container UID's BlueZ access and an adapter capable of concurrent
  BLE and the existing bluez audio sink; scan while music plays.
- Identify the actual controller variant, save one of each protocol, restart
  the assistant, and confirm the saved selections survive.
- Test on/off, RGB primaries, brightness 0/50/100 and all three modes through
  the Lights page and assistant requests. Check multiple-device Agent selection.
- Unplug a strip: confirm bounded failure, truthful Health, responsive voice
  requests, and recovery when it returns. Close the vendor phone app first.
- Check the speaker keeps playing through discovery, writes and reconnects.
- Disable lights and confirm neither scans nor writes reach BlueZ.
- On the Pi, a warm second light command should complete in under 1 second.
  This check is still open: it needs the Pi and a saved controller, it was
  not run for this change, and no timing was measured.

No hardware, speaker coexistence or Pi deployment was tested during implementation.
The warm-command timing check above is still open.
