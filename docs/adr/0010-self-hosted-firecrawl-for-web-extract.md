# Self-hosted Firecrawl fills web_extract; SearXNG keeps web search

Hermes gets a local Firecrawl stack for `web_extract` and keeps SearXNG for
`web_search`. The two are configured independently: `web.search_backend:
searxng` with `SEARXNG_URL`, and `web.extract_backend: firecrawl` with
`FIRECRAWL_API_URL=http://firecrawl-api:3002`. With no API key, no
`SEARXNG_ENDPOINT` and `keyless_fallback`/`keyless_rescue` off, Firecrawl is
extract-only and neither backend can fall through to Exa, Parallel, Firecrawl
cloud or Keenable.

Firecrawl runs as five `firecrawl-*` Compose services: the API (the only one
core can reach, over the internal `core-extract` link), Playwright for page
rendering, and redis, RabbitMQ and NUQ-Postgres on the internal
`extract-backend` bridge. Only the API and Playwright join `extract-egress`.
Compose publishes no host port; the bare Pi install publishes the API on
`127.0.0.1:3002` through its local override, like SearXNG on `127.0.0.1:8888`.
The API image is pinned to release `v2.11.162`; Playwright and NUQ-Postgres
publish no release tags, so they are pinned by their newest multi-arch sha tag
and digest.

`core` does not `depends_on` Firecrawl. Extraction is optional at runtime, the
same way `web.search` is: an unhealthy stack fails the tool call, not the
gateway, voice or timers.

**Status:** accepted 2026-12-11. Implements the `web_extract` half left open by
[ADR-0009](0009-hermes-is-the-core.md).

## Considered Options

- **Use Firecrawl for search as well:** rejected. SearXNG already works, is
  lighter, and keeps search independent of the browser stack.
- **Run Firecrawl cloud or another hosted extractor:** rejected. Page content
  is exactly the kind of data that should not leave the Pi, and the keyless
  vendor ring would allow silent fallthrough.
- **Build the API from source instead of the release image:** rejected for the
  API. The published `v2.11.162` image is multi-arch and matches the release.
  Playwright and NUQ-Postgres have no release image, so a local wrapper pins
  their sha tags; building them from source remains the fallback if those
  images ever stop being multi-arch.

## Consequences

- The Pi carries one more always-on stack (about 5 GiB of memory limits across
  five services, mostly the API's several Node processes). Core stays healthy
  without it, but `scripts/deploy.sh` waits for every Compose service, so an
  unhealthy Firecrawl service fails a deploy. A 4 GB Pi is too small once voice
  and the other services are running.
- `FIRECRAWL_POSTGRES_PASSWORD` should be a private random `.env` value on the
  Pi; local runs fall back to a non-secret internal default. `POSTGRES_DB` must
  remain `postgres` for the upstream image.
- The durable Firecrawl state is one named volume (`firecrawl-postgres-data`).
  Redis and RabbitMQ are intentionally ephemeral.
- The legacy Go `assistant/tools/web/` tool is untouched; this changes the
  Hermes core only.
- The Playwright and NUQ-Postgres pins are newer upstream builds than the
  `v2.11.162` API. A live scrape of a static page and a JavaScript-rendered page
  through Playwright and the NUQ queue passed on this combination; re-run that
  smoke whenever any of the three pins changes.
- `firecrawl-api` parses untrusted pages and shares `core-extract` with core,
  so it can reach the core API on `:8642`. That API requires
  `CLANKA_CORE_API_KEY`, which `scripts/doctor.sh` fails the deploy without.
- Firecrawl's own SSRF guards (private, loopback, link-local and CGNAT/tailnet
  ranges refused before fetch and in Playwright navigation) are the only
  egress filter on `extract-egress`; there is no network-level allowlist, and
  a DNS-rebinding race between check and connect remains possible.
- The same change lets the agent write its persona in `HERMES_HOME`, narrowly:
  `HERMES_WRITE_SAFE_ROOT` lists the workspace plus exactly `SOUL.md`,
  `memories/` and `skills/`, so the agent can maintain its persona while
  `config.yaml`, `cron/`, `hooks/`, `plugins/` and the Hermes source stay out
  of the file tools' reach.
