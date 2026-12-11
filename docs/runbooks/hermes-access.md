# Hermes owner access and denial checks

Owner-only tailnet access for the Hermes core ([T-05](../evidence/t05-hermes-access.md)).
This runbook covers the Tailscale policy, the two Serve routes, denial proof and
the separation between the Webapp and API credentials. The Compose sandbox and
credential backup/restore are separate: [hermes-credentials.md](hermes-credentials.md).

## Surfaces and auth

| Surface | Staged target | Auth | Notes |
| --- | --- | --- | --- |
| Stock Webapp | `https://<pi-name>.<tailnet>.ts.net:8443` → `127.0.0.1:9120` | `CLANKA_CORE_WEBAPP_USERNAME` / `_PASSWORD`; stable `_SECRET` | The browser uses only this sign-in. Keep `CLANKA_CORE_WEBAPP_PUBLIC_URL` set to the exact origin so the WebSocket ticket and origin match ([T-03 evidence](../evidence/t03-hermes-webapp.md)). |
| Voice API | internal `core-voice` (`http://core:8642`) / host loopback `127.0.0.1:8642` | `API_SERVER_KEY` (`CLANKA_CORE_API_KEY`) | The Go bridge uses the internal `core-voice` network; local host checks use loopback. The Webapp credentials never authorize it. |
| External API (optional) | `https://<pi-name>.<tailnet>.ts.net:8444` → `127.0.0.1:8642` | same API bearer | Add this route only when an external `/v1` client needs it. Keep the bearer; the tailnet grant is not authentication. |

The two credentials are independent: a Webapp session does not open the API,
and an API bearer in a browser does not sign in to the Webapp. Do not paste the
API key into a Webapp URL or a chat.

## Policy fixture

`deploy/tailscale/hermes-core.hujson` is a merge fragment and a generic
template, not a full policy. Copy it, replace the placeholder `hosts.pi`,
`owner@example.com` and the non-owner test identity in that copy, then merge its
`hosts`, `grants` and `tests` entries into the live policy. Keep the committed
file generic; never commit real tailnet addresses or logins. The fragment grants
`tcp:8443` and `tcp:8444` to the owner only. Keep the existing 443 Dashboard
grant, SSH and unrelated policy in place; this fragment is additive.

1. Export the current policy and keep a private rollback copy in the admin
   console.
2. Audit both `grants` and legacy `acls`. Tailscale policies are additive, so a
   surviving broad allow for the Pi on 8443 or 8444 defeats the deny tests.
   Narrow or remove it.
3. Run the admin editor's validation against the **complete merged policy**.
   Both included tests must pass: the owner accepts both ports, and the
   non-owner identity is denied both. Add your real second device, tagged
   device or group as another deny test if the tailnet uses one.
4. Save the revision and retain the passing test output. Do not treat local
   JSON parsing as Tailscale policy validation.

## Serve routes

Run these on the Pi host, never inside a container:

```sh
# Webapp root on the dedicated staging port.
tailscale serve --bg --https=8443 http://127.0.0.1:9120

# Optional external API. The voice bridge does not need this.
tailscale serve --bg --https=8444 http://127.0.0.1:8642

tailscale serve status
tailscale funnel status
```

`tailscale serve status` must show only the intended targets. `tailscale funnel
status` must show no funnel route: **never** run `tailscale funnel` for 8443 or
8444. The core publishes both container ports on `127.0.0.1` only; do not add a
LAN/WAN port mapping or a `0.0.0.0` publication.

Remove a staged route by its original port and target:

```sh
tailscale serve --bg --https=8444 http://127.0.0.1:8642 off
tailscale serve --bg --https=8443 http://127.0.0.1:9120 off
```

## Owner proof

From the owner's device, with the saved policy active:

1. Open the 8443 URL. The stock sign-in form appears; sign in and load the
   Webapp. The Webapp status reports `auth_required: true` and the `basic`
   provider.
2. Request the API with the bearer and expect 200; without it expect 401. Use
   the local loopback check if the external API route is not staged.
3. Confirm the browser page HTML does not contain the API bearer.
4. Open the Workspace Files panel; it is rooted at `/workspace`. The durable
   home (`/opt/data`) stays outside the browser boundary.

## Denial proof

Record all of the following; a missing header or a stopped server is not proof.

1. **Policy test:** the merged policy's non-owner `deny` test passes in the
   admin editor.
2. **Unauthorized identity:** from a device signed in as a non-owner identity,
   open both HTTPS URLs. The connection must time out or be refused; any HTTP
   response is a policy failure.
3. **Tagged or second device:** repeat from a tagged device or a second
   non-owner device if the tailnet uses tags or device groups.
4. **Unintended network path:** from the LAN, request
   `http://<pi-lan-ip>:9120/` and `http://<pi-lan-ip>:8642/v1/models`. Both must
   fail. On the Pi, `ss -ltn 'sport = :9120'` and `ss -ltn 'sport = :8642'`
   must each show only a `127.0.0.1` listener.
5. **No Funnel:** `tailscale funnel status` shows no route, and a request to the
   public Funnel URL (if one was ever created) does not reach the core.
6. **Separate auth:** the Webapp sign-in does not authorize the API (`401` with
   the Webapp credentials), and an API bearer alone does not render an
   authenticated Webapp session (the sign-in form remains).

## Evidence

Keep sanitized results: date, policy revision, test names, HTTP status codes,
listener bindings, and the identity class (owner, non-owner, tagged) without
personal addresses or tokens. Never put a bearer, Webapp password, Spotify
token or transcript in a ticket, PR or chat. The local Compose and runtime
checks are in [T-05 evidence](../evidence/t05-hermes-access.md); the live Pi and
tailnet checks belong to the owner or the orchestrator.
