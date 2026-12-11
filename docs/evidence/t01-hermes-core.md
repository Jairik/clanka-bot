# T-01 Hermes core verification

The local rehearsal used the digest-pinned Hermes v1.0.0 image on Linux amd64,
a disposable Compose project, and a synthetic transcript. The Pi image uses
the arm64 manifest of the same index. [Image pin](../../core/Dockerfile)

| Check | Result |
| --- | --- |
| Compose policy | Passed for 10 services with zero warnings. The policy suite passed 75 assertions. |
| Deploy behavior | The existing deploy suite passed 151 assertions. |
| Runtime | One gateway reported v1.0.0. API model discovery returned HTTP 401 without a bearer key and HTTP 200 with the fixture key. |
| Shared transcript | A streaming API turn appeared in the stock Webapp sidebar after sign-in. A turn sent from that chat was visible to a subsequent streaming API request with the same session ID. Seven stored messages were observed for the session. |
| Model and search | Synthetic inference completed through OpenCode Go. Hermes `web_search` returned results through SearXNG. The config pins auxiliary requests to the same model and disables provider fallback and hosted search fallback. |
| File boundary | Hermes' file write guard allowed the fixture path under `/workspace` and denied the fixture path under `/opt/data`. The credential file had mode `0600`. |
| Replacement and rollback | `scripts/deploy.sh <commit>` selected each of two computed content-key images, then restored the first. The session row count, memory marker, and skill survived all three container starts. |

The rollback rehearsal used a core-only local Compose override with the legacy
audio and Dashboard services disabled. Legacy smoke and image pruning were
disabled for the rehearsal. The full service set and hardware remain Pi
acceptance checks.

The independent verifier reproduced the runtime, API and Webapp sign-in,
shared transcript, SearXNG, file boundary, and persistence checks in a
separate Compose project. It also reproduced content-key selection and
rollback through Compose. One SearXNG engine timed out while other engines
returned results. The independent verdict was **PASS+NOTES**.

## Voice session contract

Create the session through `POST /v1/chat/completions` with an authenticated
`X-Hermes-Session-Id` and `stream: true`. Hermes echoes the ID and sends
`chat.completion.chunk` events and a `[DONE]` sentinel over SSE. The Webapp can
attach to the API-owned chat by selecting it from the sidebar. Use that same
ID for later voice turns so those requests load the Webapp continuation.

The worker observed that opening a direct hash link before selecting the chat
landed on the welcome view. The stock sidebar is the verified entry point.
The upstream API docs specify HTTP 409 when an OpenAI-compatible request tries
to attach to a session owned by a different surface. The voice-first flow uses
an API-owned session, so that path did not require gateway attachment. [Pinned API documentation](https://github.com/NousResearch/hermes-agent/blob/v1.0.0/website/docs/user-guide/features/api-server.md)

OpenCode Go listed DeepSeek V4.1 Flash with zero days of request retention
through December 31, 2026, under its monthly renewal. [OpenCode Go privacy terms](https://opencode.ai/docs/console/go/#privacy)
