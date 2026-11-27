# Browser and Web tools

The Browser plugin registers `web_search`, `web_fetch`, and, when
Playwright is installed, interactive Chromium Tools. Browser actions
use the normal Tool guard pipeline and network authorization. Browser
artifacts use the owning thread's artifact API. Use the standard browser
tools before writing another Web client. The owner documents its network
policy in `XBotv2/browser/doc/design.md`.
