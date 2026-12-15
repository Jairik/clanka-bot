# Self-hosted Firecrawl fills web_extract; SearXNG keeps web search

Hermes gets a local Firecrawl stack for `web_extract` and keeps SearXNG for
`web_search`. The two are configured independently: `web.search_backend:
searxng` with `SEARXNG_URL`, and `web.extract_backend: firecrawl` with
`FIRECRAWL_API_URL=http://firecrawl-api:3002`. With no API key, no
`SEARXNG_ENDPOINT` and `keyless_fallback`/`keyless_rescue` off, Firecrawl is
extract-only and neither backend can fall through to Exa, Parallel, Firecrawl
cloud or Keenable.

Firecrawl runs as three `firecrawl-*` Compose services: the API (the only one
core can reach, over the internal `core-extract` link), Playwright for page
rendering, and redis on the internal `extract-backend` bridge. Only the API
and Playwright join `extract-egress`. (Amended 2026-12-14: the API image runs
`dist/src/index.js` directly instead of upstream's harness. Single-URL
`/scrape` runs inline (`skipNuq`), so the NUQ queue workers, RabbitMQ and
NUQ-Postgres were dropped; queued endpoints such as crawl, batch-scrape and
`/extract` are unavailable. `firecrawl/Dockerfile.api` fails the build if an
upstream bump stops scraping inline. Measured on the Pi: ~2.6 GB of Firecrawl
processes down to ~0.6 GB.)
Compose publishes no host port; the bare Pi install publishes the API on
`127.0.0.1:3002` through its local override, like SearXNG on `127.0.0.1:8888`.
The API image is pinned to release `v2.11.162`; Playwright publishes no
release tags, so it is pinned by its newest multi-arch sha tag and digest.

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

- The Pi carries one more always-on stack (about 2.25 GiB of memory limits
  across three services; ~0.6 GB resident). Core stays healthy
  without it, but `scripts/deploy.sh` waits for every Compose service, so an
  unhealthy Firecrawl service fails a deploy. A 4 GB Pi is too small once voice
  and the other services are running.
- Firecrawl keeps no durable state and needs no secrets; redis is ephemeral.
- The legacy Go `assistant/tools/web/` tool is untouched; this changes the
  Hermes core only.
- The Playwright pin is a newer upstream build than the `v2.11.162` API. A
  live scrape of a static page and a JavaScript-rendered page through
  Playwright passed on this combination; re-run that smoke whenever either pin
  changes.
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
