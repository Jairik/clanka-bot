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

The legacy assistant database (`assistant-data`) and its `make backup` target
are a separate backup. Do not mix the two generations in one archive.

## Backup

Use an encrypted destination outside the checkout. `age` is shown; `gpg
--encrypt --recipient <id>` is equivalent. Never put a passphrase in argv.
Never leave a plaintext archive in the repo, `/tmp` or a chat attachment.

The core (and therefore the Webapp and voice replies) is unavailable during the
stop window. Do not start a second gateway to cover it.

```sh
# Run from the checkout. Stop the one gateway so SQLite and .env are consistent.
repo="${CLANKA_REPO:-$PWD}"
cd "$repo"
compose_project="$(docker compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"
umask 077
mkdir -p "$HOME/clanka-backups"
stamp="$(date +%Y%m%d-%H%M%S)"
docker compose stop core
docker run --rm -v "${compose_project}_hermes-home:/data:ro" alpine \
  tar -C /data -czf - . |
  age -r "$AGE_RECIPIENT" -o "$HOME/clanka-backups/hermes-home-$stamp.tar.gz.age"
tar -C "$repo" -czf - .env |
  age -r "$AGE_RECIPIENT" -o "$HOME/clanka-backups/hermes-env-$stamp.tar.gz.age"
docker compose start core
```

Keep the host `.env` backup separate: it is outside the named volume. Verify
the archives decrypt and list without restoring or printing values:

```sh
age -d -i "$AGE_KEY" "$HOME/clanka-backups/hermes-home-$stamp.tar.gz.age" |
  tar -tzf - | sed -n '1,20p'
```

Record only the file name, date, size, checksum and the key identity in the
operator log. Do not record secret values, transcript content or device
identifiers. Restart core, then repeat the local checks in
[hermes-access.md](hermes-access.md#owner-proof).

## Restore

Restore into a stopped core. Never start a second gateway against the same
`hermes-home`.

```sh
repo="${CLANKA_REPO:-$PWD}"
cd "$repo"
compose_project="$(docker compose config --format json | python3 -c 'import json,sys; print(json.load(sys.stdin)["name"])')"
docker compose stop core

# Volume first: ownership and the durable .env mode are part of the restore.
age -d -i "$AGE_KEY" "$HOME/clanka-backups/hermes-home-<stamp>.tar.gz.age" |
  docker run --rm -i -v "${compose_project}_hermes-home:/data" alpine \
    sh -c 'tar -C /data -xzf - && chown -R 10000:10000 /data && chmod 0600 /data/.env'

# Host inputs second.
age -d -i "$AGE_KEY" "$HOME/clanka-backups/hermes-env-<stamp>.tar.gz.age" |
  tar -C "$repo" -xzf -
chmod 600 "$repo/.env"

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
- The local runtime fixture in `scripts/tests/t05_access_test.sh` uses synthetic
  values only; it proves the boundary, not a real restore. A real restore drill
  is an owner action.
