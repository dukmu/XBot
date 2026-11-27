# Browser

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
backend `yandex`, region `wt-wt` and safesearch `moderate`. The default network
timeout is 20 seconds, the response limit is 5,000,000 bytes and private
addresses are disabled. The browser runs headless with a 30-second timeout.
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
