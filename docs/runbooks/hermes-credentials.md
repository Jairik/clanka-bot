# Hermes core credential backup and restore

Private backup and restore for the T-05 credential boundary. The core owns its
provider key, API key, Webapp sign-in and the opt-in integration credentials.
The voice bridge shares the core API key (`VOICE_HERMES_API_KEY`) and speaker
token (`VOICE_MCP_TOKEN`) while keeping its own run-marker volume; the legacy
assistant and the Soloist receiver keep their own credentials and must not be
merged with core.

## What lives where

| Item | Location | Notes |
| --- | --- | --- |
| Compose inputs | `<checkout>/.env`, gitignored, mode `0600` | `CLANKA_CORE_API_KEY`, `CLANKA_CORE_WEBAPP_*`, `OPENCODE_GO_API_KEY`, the `CLANKA_*` integration opt-ins and tokens |
| Durable Hermes env | `<project>_hermes-home:/opt/data/.env`, mode `0600` | Written by `core/provision.py` from nonempty Compose values: API key, provider key, `VOICE_MCP_TOKEN`, GitHub/ntfy/lights tokens and Spotify client settings |
| Hermes config | `.../config.yaml`, mode `0600` | No literal secret; references `${NAME}` from the durable `.env` |
| Spotify grant | `.../auth.json` | The official plugin's PKCE tokens; rotates through the plugin login |
| Sessions and memory | `.../state.db`, `sessions/`, `memories/`, `skills/`, `cron/` | Personal data, not a credential; still encrypt and restrict the archive |
| Soloist receiver key | `~/.cache/clanka/soloist/api-key` | Private to `soloist`; never in the core home or this archive |
| Voice state | `voice-state` volume | Run markers only; no credential |

The legacy `assistant-data`, `assistant-voices` and `assistant-samples`
volumes are a separate generation. `scripts/backup.sh --include-legacy` can
snapshot them read-only alongside the core home, but nothing is imported
between generations and a backup never mutates them.

## Backup

`scripts/backup.sh` owns the safe path: it resolves the Compose project, stops
`core` around a read-only snapshot (unless `--no-stop`), writes a mode-0600
archive, verifies it lists cleanly and restarts `core`. Use an encrypted
destination outside the checkout. `age` is shown; `gpg --encrypt --recipient
<id>` is equivalent. Never put a passphrase in argv, and never leave a plaintext
archive in the repo, `/tmp` or a chat attachment.

The core (and therefore the Webapp and voice replies) is unavailable during the
stop window. Do not start a second gateway to cover it.

```sh
# Run from the checkout. Stops/starts core and writes a 0600 archive.
AGE_RECIPIENT="$AGE_RECIPIENT" bash scripts/backup.sh \
  --out "$HOME/clanka-backups/hermes-home-$(date +%Y%m%d-%H%M%S).tar.gz.age"
# Add the legacy data/voice/wake volumes read-only:
bash scripts/backup.sh --include-legacy --out "$HOME/clanka-backups/hermes-home-$(date +%Y%m%d-%H%M%S).tar.gz"
# Keep the host inputs, which live outside the named volume, separate:
tar -C "$PWD" -czf - .env |
  age -r "$AGE_RECIPIENT" -o "$HOME/clanka-backups/hermes-env-$(date +%Y%m%d-%H%M%S).tar.gz.age"
```

Verify an encrypted archive decrypts and lists without restoring or printing
values:

```sh
age -d -i "$AGE_KEY" "$HOME/clanka-backups/hermes-home-<stamp>.tar.gz.age" |
  tar -tf - | sed -n '1,20p'
```

Record only the file name, date, size, checksum and the key identity in the
operator log. Do not record secret values, transcript content or device
identifiers. Restart core (the script already does), then repeat the local
checks in [hermes-access.md](hermes-access.md#owner-proof).

## Restore

Restore into a stopped core. Never start a second gateway against the same
`hermes-home`. `scripts/backup.sh` holds the deploy flock, refuses while
`core` runs or while any container on the host (even in another Compose
project) still mounts the target volume, recreates a wiped volume with the
Compose labels, and swaps the extracted tree in atomically: a failed restore
puts the original files back, and a successful one removes stale files that
were not in the archive. Hermes volumes are extracted as `10000:10000` with
`/data/.env` mode 0600; legacy `assistant-data`/`assistant-voices`/
`assistant-samples` volumes use `ASSISTANT_UID:ASSISTANT_GID` (default
`1000:1000`) and keep `/data/assistant.db` mode 0600.

```sh
docker compose stop core
AGE_IDENTITY_FILE="$AGE_KEY" bash scripts/backup.sh \
  --restore "$HOME/clanka-backups/hermes-home-<stamp>.tar.gz.age" \
  --volume hermes-home

# Host inputs second.
age -d -i "$AGE_KEY" "$HOME/clanka-backups/hermes-env-<stamp>.tar.gz.age" |
  tar -C "$PWD" -xzf -
chmod 600 "$PWD/.env"

docker compose up -d --force-recreate core
```

A nonempty Compose value rewrites its durable key on boot; an empty Compose
value leaves the restored durable value alone. Restore both archives together
unless you deliberately want the existing host `.env` to win.

Verify after restore:

- `docker compose ps core` is healthy and there is exactly one gateway.
- `curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8642/v1/models`
  returns `401`, and `200` with the restored bearer.
- The stock Webapp sign-in works with the restored `CLANKA_CORE_WEBAPP_*`
  values, and the API bearer is absent from the page HTML.
- `config.yaml` still pins `opencode-go`, `deepseek-v4.1-flash`, SearXNG and
  `fallback_providers: []`; the Webapp origin and `/workspace` file root are
  intact.
- If `auth.json` was not restored or Spotify revoked the grant, run the
  documented PKCE login again. Do not copy the Soloist key in.

## Rotation

Update the host `.env` with an editor, never with a value on a command line,
then recreate the affected service. Both the API key and the Webapp secret are
single points of failure for their own surface.

| Credential | Rotation |
| --- | --- |
| API key | `openssl rand -hex 32` → `CLANKA_CORE_API_KEY`; recreate `core` and `voice` so both use the new bearer |
| Webapp password/secret | Change in `.env`; recreate `core`; existing browser sessions log out |
| OpenCode Go provider key | Rotate in the owner's provider console; update `OPENCODE_GO_API_KEY`; recreate `core` |
| GitHub / ntfy | Rotate at the provider; update `CLANKA_GITHUB_MCP_TOKEN` or `CLANKA_NTFY_TOKEN`; recreate `core` |
| Spotify | Re-run the plugin PKCE login; the new `auth.json` replaces the grant |
| Soloist receiver | Use `scripts/soloist-setup.sh` and its private directory; it is not part of this archive |

To disable an integration, clear its `CLANKA_*_ENABLED` switch, remove the
durable key (`GITHUB_MCP_TOKEN`, `NTFY_*`, `LIGHTS_MCP_TOKEN`) from the Hermes
home `.env`, and remove or disable its registration in `config.yaml` (see
[docs/deploy.md](../deploy.md)) before restarting. Clearing only the Compose
switch or removing only the token leaves a dangling `${...}` reference in
`config.yaml`.

## Boundaries

- `core/provision.py` writes the provisioned durable `.env` keys on boot (stock
  stage2 generates an initial `API_SERVER_KEY` only if omitted, and operators
  edit the file only for explicit revocation/cleanup); keep secrets out of
  `config.yaml` and out of literal Compose `environment:` values.
- Backups contain personal data and tokens. Encrypt them, restrict the
  directory, and delete old copies deliberately.
- The Compose policy (`scripts/check-compose.sh`) allows only the core's own
  environment names and the two named volumes. A backup command that mounts a
  host path into core is a policy violation, not a shortcut.
- The local runtime fixtures `scripts/tests/t05_access_test.sh` and
  `make t06-rehearsal` use synthetic values only. They prove the boundary and a
  disposable backup/restore, not a real Pi restore; the production drill is an
  owner action.
