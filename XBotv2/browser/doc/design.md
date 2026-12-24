# Browser

## Plugin contract

### Loading and configuration

Tree `browser` is optional and child-compatible. `BrowserConfig` defaults to a 20-second network timeout and a 5 MB fetch limit. Interactive browsing also requires Playwright.

### Public surfaces and ownership

`web_search` and `web_fetch` and the available `browser_*` actions register through Tools. Screenshots are thread-scoped artifacts. Access depends on the active role and outgoing network policy.

### Events and failure behavior

Search, fetch and browser requests query `CHECK_NETWORK_ACCESS`. Fetch checks each redirect. Denied or failed operations return Tool outcomes. The facet drains its clients in `pre_stop`.

### Model context and cache

The provider receives allowed Tool schemas and outputs, including artifact refs for screenshots. No request-time browser state is added to the system message. Discovery keeps the base schemas stable. Enabling a new family can change the catalog.

### State and lifecycle

Lazy HTTP/Chromium handles and temporary page references are thread runtime state. Disposal closes both. Selected screenshots remain accessible through the artifact owner.

### Verification

Use `browser/tests/test_browser.py` for response bounds, redirect checks and Tool errors. Run real browser checks only for supported interactive behavior.

The browser plugin registers `web_search` and `web_fetch` through the standard
Tool service. When Playwright is installed, it also registers `browser_open`,
`browser_snapshot`, `browser_click`, `browser_fill`, `browser_press`,
`browser_select`, `browser_screenshot` and `browser_close`. Install the
`xbotv2[browser]` extra and run `python -m playwright install chromium` in the
runtime environment. The plugin registers tool schemas through AgentLoop and
stores screenshots as thread artifacts. It closes its lazy HTTP client and
Chromium session on plugin disposal. Page element references
are temporary and can become stale after a page change.

`BrowserConfig` is validated when the plugin is applied. Defaults are search
backends `bing,brave,duckduckgo,yandex`, region `wt-wt` and safesearch `moderate`. The default network
timeout is 20 seconds, the response limit is 5,000,000 bytes and private
addresses are disabled. The browser runs headless with a 30-second timeout. Search can select one
source and returns each URL once. A destination rejected by DNS policy reports
`web_destination_blocked`.
`web_fetch` checks each URL and redirect through the thread's
`coretools/check-network-access` Hook. Search and Chromium use the same Hook
for thread-level network permission. Chromium's proxy validates destinations
at connection time. Local file URLs use the executor selected by
`coretools/filesystem-executor`. Sandbox can supply both policies.

For example, an Agent can call `web_fetch` with `{"url":"https://example.com"}`
through the normal registry and guards; use `browser_open` and subsequent
browser Tools when rendering or interaction is needed. The public configuration
models are in `api/models.py`; browser, HTTP and proxy implementation is in
`impl/`. There are no plugin-owned commands or persisted browser sessions.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`search.backend` accepts DDGS backend names or a comma-separated list.
Sources are tried in order until one returns results. The bundled list
starts with `bing`, which uses the Bing-powered Yahoo backend in DDGS.
`wt-wt` is the worldwide default. An Agent can choose a source for one query
with `source`. For example, `web_search({"query":"Python pathlib 文档","source":"duckduckgo","region":"cn-zh"})`.
A regional query or
strict SafeSearch skips the Yahoo backend because that adapter ignores
those controls. Other backends receive the locale and SafeSearch values.
`network.timeout` is in seconds, `max_bytes` bounds decoded fetch bytes,
and `private_access` controls whether private or local destinations are
allowed. Search and fetch inherit proxy environment variables from the XBot
process. They honor `NO_PROXY` for the shared proxy variables and then check
`SOCKS_PROXY`, the scheme's `HTTPS_PROXY` or `HTTP_PROXY`, and `ALL_PROXY`
in that order. DDGS can use its own inherited `DDGS_PROXY` when no proxy
is passed to it. Fetch connects to the checked address and verifies HTTPS
using the destination hostname.

The runtime log's `browser` category records the search backend, region,
proxy selection and result count. Fetch records the destination hostname,
route, HTTP status and duration. Failed fetches also record the stage and
reason. These events exclude search text, URL paths and query parameters,
response bodies, and proxy credentials. Set the `browser` category to DEBUG
to trace redirects and individual connections.
`session.headless` and `session.timeout` control Chromium. The runtime's
network authorization still applies to both static and interactive Web tools.

```yaml
plugins:
- id: browser
  config:
    search:
      backend: bing,brave,duckduckgo,yandex
      region: wt-wt
      safesearch: moderate
    network:
      timeout: 20
      max_bytes: 5000000
      private_access: false
    session:
      headless: true
      timeout: 30
```
