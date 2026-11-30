# Browser

## Plugin contract

### Loading and configuration

Tree `browser` is optional and child-compatible. `BrowserConfig` defaults to a 20-second network timeout and a 5 MB fetch limit. Interactive browsing also requires Playwright.

### Public surfaces and ownership

`web_search` and `web_fetch` and the available `browser_*` actions register through Tools. Screenshots are thread-scoped artifacts. Access depends on the active role and outgoing network policy.

### Events and failure behavior

Search, fetch and browser requests query `CHECK_NETWORK_ACCESS`. Fetch checks each redirect. Denied or failed operations return Tool outcomes. The facet drains its clients in `pre_stop`.

### Model context and cache

The provider receives allowed Tool schemas and outputs, including artifact refs for screenshots. No request-time browser state is added to the system message. Discovery or enabling interactive tools can change the schema set.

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
backends `brave,duckduckgo,yandex`, region `wt-wt` and safesearch `moderate`. The default network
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
