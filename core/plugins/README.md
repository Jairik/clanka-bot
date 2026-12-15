# Hermes plugins

`alarm/` is clanka's own: timers and alarms on the Pi speaker, with a daemon
(`hermes-alarm.service`), custom sounds, voice stop and a spoken debrief. See
[alarm/README.md](alarm/README.md). Edit it in place.

## Vendored

`spotify/` is the official NousResearch Spotify plugin, copied verbatim from
the catalog entry at the T-04 pin:

| Item | Value |
| --- | --- |
| Catalog | `plugin-catalog/spotify.yaml` in the pinned Hermes release |
| Repository | <https://github.com/NousResearch/hermes-official-plugins> |
| Revision | `f814c83d070944b376f16b20379867d64cef3d4b` |
| Version | `2.2.1` |
| License | `spotify/LICENSE` |

The plugin is vendored instead of installed at boot so the pinned image never
depends on GitHub at startup. `core/provision.py` seeds it into
`$HERMES_HOME/plugins/spotify` only when `CLANKA_SPOTIFY_ENABLED` is true and
the destination does not exist. An existing tree is an operator-owned copy and
wins; delete that directory to adopt a newer vendored revision.

Do not edit these files in place. Update the pin in the table, replace the
tree, and run the Spotify fixture (`bash scripts/tests/t04_integrations_test.sh`).
