import { expect, test, type Page, type Route } from "@playwright/test";
import type { ArtifactRef, JsonObject, SessionStatsData } from "../src/api/types";
import type { ConversationRecord, ServerEvent, ToolCall } from "../src/api/wire";

const exampleHeredoc = "cat <<'END'\n  $HOME \\ path [literal]\nEND";

test.beforeEach(async ({ page }) => {
  await mockProtocol(page);
  await page.goto("/");
});

test("opens VS Code-style settings scopes and applies the theme locally", async ({ page }) => {
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByRole("button", { name: "Open settings" }).click();
  const settings = page.getByRole("dialog", { name: "Global settings" });
  await expect(settings).toBeVisible();

  await settings.getByRole("radio", { name: /Dark/ }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute("content", "#0f1115");
  await settings.getByRole("radio", { name: /Light/ }).click();
  await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
  await expect(page.locator('meta[name="theme-color"]')).toHaveAttribute("content", "#ffffff");

  await settings.getByRole("button", { name: "Session" }).click();
  await expect(page.getByRole("dialog", { name: "Session settings" })).toContainText("Open a session");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Session settings" })).toHaveCount(0);
});

test("edits plugin configuration through the declared schema catalog", async ({ page }) => {
  await openDemoSession(page);
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByRole("button", { name: "Open settings" }).click();
  const settingsDialog = page.getByRole("dialog");
  await settingsDialog.getByRole("button", { name: "Workspace", exact: true }).click();
  const dialog = page.getByRole("dialog", { name: "Workspace settings" });
  await expect(dialog.getByRole("heading", { name: "Plugin configuration" })).toBeVisible();
  const list = dialog.getByRole("navigation", { name: "Plugin configurations" });
  await expect(list.getByRole("button")).toHaveText(["compact"]);
  await expect(dialog.getByText("1 plugin declares no configuration")).toBeVisible();
  await list.getByRole("button", { name: "compact", exact: true }).click();
  const save = dialog.getByRole("button", { name: "Save plugin configuration" });
  await expect(save).toBeDisabled();
  const request = page.waitForRequest((candidate) => (
    candidate.method() === "PATCH"
    && candidate.url().endsWith("/plugin-config/compact?scope=workspace")
  ));
  await dialog.getByLabel("automatic").uncheck();
  await expect(dialog.getByText("Unsaved changes")).toBeVisible();
  await expect(save).toBeEnabled();
  await dialog.getByRole("button", { name: "Discard" }).click();
  await expect(save).toBeDisabled();
  await dialog.getByLabel("automatic").uncheck();
  await save.click();
  expect((await request).postDataJSON()).toMatchObject({ config: { automatic: false } });
  await expect(dialog.getByText("Saved")).toBeVisible();
});

test("collapses the sidebar and restores session search on expand", async ({ page }) => {
  test.skip((page.viewportSize()?.width || 0) <= 760, "mobile uses the overlay sidebar");
  await page.getByRole("button", { name: "Collapse sidebar" }).click();
  const search = page.getByRole("textbox", { name: "Search current page" });
  await expect(search).toBeHidden();
  await page.getByRole("button", { name: "Expand sidebar" }).click();
  await search.fill("Historical");
  await expect(page.getByTitle("history-session")).toBeVisible();
  await expect(page.getByTitle("demo-session")).toBeHidden();
});

test("renders an active workbench without overflow", async ({ page }, testInfo) => {
  await openDemoSession(page);
  const restoredTool = page.locator('details.tool-block[data-tool="filesystem_read"]');
  await expect(restoredTool).toHaveCount(1);
  await expect(restoredTool).toHaveAttribute("data-state", "success");
  if ((page.viewportSize()?.width || 0) <= 580) {
    await page.getByRole("button", { name: "Runtime settings" }).click();
    const controls = page.locator(".mobile-runtime-menu");
    await expect(controls.getByRole("combobox", { name: "Agent" })).toBeVisible();
    await expect(controls.getByRole("combobox", { name: "Provider" })).toBeVisible();
    await page.getByRole("button", { name: "Runtime settings" }).click();
  }
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Review the API boundary");
  await composer.press("Enter");

  await expect(page.getByText("Think", { exact: true })).toBeVisible();
  await page.getByText("Think", { exact: true }).click();
  await expect(page.locator(".reasoning-content").getByText("I am checking the public resources.", { exact: true })).toBeVisible();
  await expect(page.getByText(
    "The Web client remains behind the typed v3 API.",
    { exact: true },
  )).toHaveCount(1);
  await expect(page.getByText("filesystem_read", { exact: true })).toBeVisible();
  await expect(page.locator(".tool-details")).toHaveCount(0);
  await page.getByText("filesystem_read", { exact: true }).click();
  const argumentsDisclosure = page.locator("details[aria-label='Arguments']");
  await expect(argumentsDisclosure).toBeVisible();
  await argumentsDisclosure.getByText("Arguments", { exact: true }).click();
  await expect(argumentsDisclosure.getByText("path", { exact: true })).toBeVisible();
  await expect(argumentsDisclosure.getByText("docs/sdk.md", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Close details" })).toHaveCount(0);
  await page.getByRole("button", { name: "Inspect", exact: true }).click();
  await page.getByRole("button", { name: "Close details" }).click();
  const jobDock = page.getByRole("button", { name: "1 active background job" });
  await jobDock.click();
  await expect(page.getByText("Explorer: inspect protocol boundaries", { exact: true })).toBeVisible();
  await jobDock.click();
  await page.getByRole("button", { name: /Context \d+% used/ }).click();
  await expect(page.getByRole("dialog", { name: "Context usage" })).toContainText("1.2k / 32k");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("status", { name: "Session usage" })).toContainText("2 turns · 2 steps");
  await expect(page.getByRole("status", { name: "Session usage" })).toContainText("Input 1.1K · Output 290");

  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow).toBeLessThanOrEqual(0);
  await page.screenshot({ path: testInfo.outputPath("workbench.png"), fullPage: true });
});

test("answers a permission request through the interaction endpoint", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Write a report");
  await composer.press("Enter");

  const approval = page.getByRole("group", { name: "Approval details" });
  await expect(approval).toBeVisible();
  await expect(approval).toHaveCount(1);
  await expect(approval.locator(".permission-tool strong")).toHaveText("write");
  const response = page.waitForRequest((request) => request.url().endsWith("/interactions/permission-response"));
  await approval.getByRole("button", { name: "Allow once" }).click();
  expect((await response).postDataJSON()).toEqual({ request_id: "permission-1", decision: "allow", scope: "once" });
  await expect(approval).toBeHidden();
});

test("rebuilds an unanswered approval after a reload", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Write a report");
  await composer.press("Enter");
  const approval = page.getByRole("group", { name: "Approval details" });
  await expect(approval).toBeVisible();

  await page.reload();

  await expect(approval).toBeVisible();
  await expect(approval.locator(".permission-tool strong")).toHaveText("write");
});

test("renders task state as a checklist", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Plan the fix");
  await composer.press("Enter");

  const update = page.getByText("Update to-do list", { exact: true });
  await expect(update).toBeVisible();
  await expect(page.getByText("1/2 completed · Verifying the fix", { exact: true })).toBeVisible();
  await update.click();
  await expect(page.getByRole("region", { name: "Task list" })).toContainText("Inspect the bug");
  await expect(page.getByRole("region", { name: "Task list" })).toContainText("Verifying the fix");
  await expect(page.getByRole("region", { name: "Task list" })).toContainText("1 in progress");
  await expect(page.getByRole("region", { name: "Task list" })).toContainText("1 completed");
});

test("renders an applied file edit as a bounded diff", async ({ page }, testInfo) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Edit file with a long replacement");
  await composer.press("Enter");

  await expect(page.getByText("edit", { exact: true })).toBeVisible();
  await page.getByText("edit", { exact: true }).click();
  const diff = page.locator("[data-diff]");
  await expect(diff.getByText("src/app.py", { exact: true })).toBeVisible();
  await expect(diff.getByText("old implementation", { exact: true })).toBeVisible();
  await expect(diff.getByText("replacement-10", { exact: true })).toHaveCount(0);
  await diff.screenshot({ path: testInfo.outputPath("edit-diff.png") });
  await diff.getByRole("button", { name: /Show \d+ hidden diff lines/ }).click();
  await expect(diff.getByText("replacement-10", { exact: true })).toBeVisible();
  await expect(diff).toContainText("└ +20 -1 · 1 file");
  const artifact = page.getByRole("link", { name: "Open artifact edit-report.txt" });
  await expect(artifact).toBeVisible();
  await expect(artifact).toHaveAttribute(
    "href",
    /\/sessions\/demo-session\/threads\/agent\/artifacts\/tool_results\/edit-report\.txt$/,
  );
});

test("restores historical sessions and their workspaces", async ({ page }) => {
  await openDemoSession(page);
  const mobile = (page.viewportSize()?.width || 0) <= 820;
  if (mobile) await page.getByRole("button", { name: "Open sessions" }).click();

  await page.getByTitle("history-session").click();
  await expect(page.getByText("Think", { exact: true })).toBeVisible();
  await page.getByText("Think", { exact: true }).click();
  await expect(page.locator(".reasoning-content").getByText("I checked the persisted context.", { exact: true })).toBeVisible();
  if (mobile) {
    await expect(page.getByText("A persisted answer from history.", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Open sessions" }).click();
    await expect(page.getByRole("button", { name: /Historical review.*workspace\/history/ })).toBeVisible();
  } else {
    await expect(page.getByRole("main").getByTitle("/workspace/history")).toBeVisible();
  }

  await page.getByTitle("demo-session").click();
  if (mobile) {
    await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
    await page.getByRole("button", { name: "Open sessions" }).click();
    await expect(page.getByRole("button", { name: /Demo session.*workspace\/XBot/ })).toBeVisible();
  } else {
    await expect(page.getByRole("main").getByTitle("/workspace/XBot")).toBeVisible();
  }
  await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
});

test("opens a subagent as an independent thread with its own history", async ({ page }) => {
  await openDemoSession(page);
  const mobile = (page.viewportSize()?.width || 0) <= 820;
  if (mobile) await page.getByRole("button", { name: "Open sessions" }).click();
  const request = page.waitForRequest((candidate) => (
    candidate.method() === "POST"
    && candidate.url().endsWith("/sessions/demo-session/threads")
    && candidate.postDataJSON().thread_id === "subagent-research"
  ));
  await page.getByRole("button", { name: /researcher.*subagent-research/ }).click();
  await request;
  await expect(page.getByText("Subagent inspected the persistence boundary.", { exact: true })).toBeVisible();
});

test("renames and removes a workspace without deleting its sessions", async ({ page }) => {
  await openDemoSession(page);
  const mobile = (page.viewportSize()?.width || 0) <= 820;
  if (mobile) await page.getByRole("button", { name: "Open sessions" }).click();

  await page.getByRole("button", { name: "More actions for workspace XBot" }).click();
  await page.getByRole("menuitem", { name: "Move down" }).click();
  const workspaceRows = page.locator(".workspace-toggle");
  await expect(workspaceRows.nth(0)).toContainText("History");
  await expect(workspaceRows.nth(1)).toContainText("XBot");

  await page.getByRole("button", { name: "More actions for workspace XBot" }).click();
  await page.getByRole("menuitem", { name: "Rename" }).click();
  const title = page.getByRole("textbox", { name: "Workspace title" });
  await title.fill("XBot core");
  await page.getByRole("button", { name: "Save workspace title" }).click();
  await expect(page.getByRole("button", { name: "More actions for workspace XBot core" })).toBeVisible();

  await page.getByRole("button", { name: "More actions for workspace XBot core" }).click();
  await page.getByRole("menuitem", { name: "Remove" }).click();
  await expect(page.getByText("Sessions are kept.")).toBeVisible();
  await page.getByRole("button", { name: "Remove", exact: true }).click();
  await expect(page.getByTitle("demo-session")).toBeVisible();
});

test("renames a session through its row menu without refreshing the catalog", async ({ page }) => {
  await openDemoSession(page);
  const mobile = (page.viewportSize()?.width || 0) <= 820;
  if (mobile) await page.getByRole("button", { name: "Open sessions" }).click();

  await page.getByRole("button", { name: "More actions for Demo session" }).click();
  await page.getByRole("menuitem", { name: "Rename" }).click();
  const title = page.getByRole("textbox", { name: "Session title" });
  await title.fill("Renamed session");
  const renameRequest = page.waitForRequest((request) => (
    request.method() === "PATCH" && request.url().endsWith("/sessions/demo-session")
  ));
  await page.getByRole("button", { name: "Save session title" }).click();
  await renameRequest;
  await expect(page.getByRole("button", { name: /Renamed session.*workspace\/XBot/ })).toBeVisible();
});

test("persists manual session order within a workspace", async ({ page }) => {
  await openDemoSession(page);
  const mobile = (page.viewportSize()?.width || 0) <= 820;
  if (mobile) await page.getByRole("button", { name: "Open sessions" }).click();

  await page.getByRole("button", { name: /^XBot.*workspace\/XBot/ }).click();
  await page.getByRole("button", { name: "More actions for Demo session" }).click();
  const request = page.waitForRequest((candidate) => (
    candidate.method() === "POST"
    && candidate.url().endsWith("/workspaces/ws-xbot/sessions/second-session/order")
  ));
  await page.getByRole("menuitem", { name: "Move down" }).click();
  await request;

  const rows = page.getByRole("navigation", { name: "Sessions" }).locator(".session-row");
  await expect(rows.nth(0)).toContainText("Second session");
  await expect(rows.nth(1)).toContainText("Demo session");
});

test("opens a new blank session in the current workspace", async ({ page }) => {
  await openDemoSession(page);
  const openRequest = page.waitForRequest((request) => (
    request.method() === "POST"
    && request.url().endsWith("/sessions")
    && request.postDataJSON().mode === "new"
  ));

  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByRole("button", { name: "New session" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Create" }).click();

  expect((await openRequest).postDataJSON()).toMatchObject({
    workspace_root: "/workspace/XBot",
    mode: "new",
  });
  await expect(page.locator(".message-block, .tool-block")).toHaveCount(0);
});

test("archives and restores a session without deleting its history", async ({ page }) => {
  await openDemoSession(page);
  const mobile = (page.viewportSize()?.width || 0) <= 820;
  if (mobile) await page.getByRole("button", { name: "Open sessions" }).click();

  await page.getByRole("button", { name: "More actions for Demo session" }).click();
  await page.getByRole("menuitem", { name: "Archive" }).click();
  await page.getByRole("button", { name: "Archived", exact: true }).click();
  await expect(page.getByTitle("demo-session")).toBeVisible();
  await page.getByRole("button", { name: "More actions for Demo session" }).click();
  await page.getByRole("menuitem", { name: "Restore" }).click();
  await expect(page.getByTitle("demo-session")).toBeHidden();
  await page.getByRole("button", { name: "All sessions", exact: true }).click();
  await expect(page.getByTitle("demo-session")).toBeVisible();
  await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
});

test("discovers and executes server commands without sending a chat message", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  const messages: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "POST" && request.url().endsWith("/messages")) messages.push(request.url());
  });
  await composer.fill("/st");
  await expect(page.getByRole("option", { name: /status.*server/i })).toBeVisible();
  await composer.press("Tab");
  await expect(composer).toHaveValue("/status");
  const commandRequest = page.waitForRequest((request) => (
    request.method() === "POST" && request.url().endsWith("/commands")
  ));
  await composer.press("Enter");
  expect((await commandRequest).postDataJSON()).toEqual({ raw: "/status" });
  await expect(page.getByRole("region", { name: "/status result" })).toContainText("session_id=demo-session thread_id=agent");
  await expect(page.locator(".notice-row")).toHaveCount(0);
  expect(messages).toEqual([]);
});

test("shows help as a searchable command directory", async ({ page }, testInfo) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("/help");
  await composer.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Commands" });
  await expect(dialog).toBeVisible();
  await expect(dialog.locator("article")).toHaveCount(10);
  await page.screenshot({ path: testInfo.outputPath("command-help.png"), fullPage: true });
  await dialog.getByPlaceholder("Search name, description, or usage").fill("status");
  await expect(dialog.locator("article")).toHaveCount(1);
  await expect(dialog).toContainText("Show session status");
  await dialog.locator("article").getByRole("button").click();
  await expect(composer).toHaveValue("/status");
  await expect(composer).toBeFocused();
  await expect(dialog).toBeHidden();
  await expect(page.locator(".notice-row")).toHaveCount(0);
});

test("pastes a clipboard image directly into the composer", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await expect(composer).toBeEnabled();
  await composer.evaluate((element) => {
    const transfer = new DataTransfer();
    const bytes = Uint8Array.from(atob("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="), (character) => character.charCodeAt(0));
    transfer.items.add(new File([bytes], "clipboard.png", { type: "image/png" }));
    element.dispatchEvent(new ClipboardEvent("paste", {
      bubbles: true,
      cancelable: true,
      clipboardData: transfer,
    }));
  });
  const thumbnail = page.getByRole("img", { name: "clipboard.png" });
  await expect(thumbnail).toBeVisible();
  await thumbnail.click();
  await expect(page.getByRole("dialog", { name: "Preview clipboard.png" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog", { name: "Preview clipboard.png" })).toBeHidden();
  const messageRequest = page.waitForRequest((request) => request.method() === "POST" && request.url().endsWith("/messages"));
  await page.getByRole("button", { name: "Send" }).click();
  expect((await messageRequest).postDataJSON()).toMatchObject({
    media: [{ media_type: "image/png" }],
  });
});

test("accepts a file through the DSh whole-window drop surface", async ({ page }) => {
  await openDemoSession(page);
  await expect(page.getByRole("textbox", { name: "Message XBot" })).toBeEnabled();
  await page.evaluate(() => {
    const transfer = new DataTransfer();
    transfer.items.add(new File(["report"], "drop.txt", { type: "text/plain" }));
    document.dispatchEvent(new DragEvent("dragenter", { bubbles: true, cancelable: true, dataTransfer: transfer }));
    (window as typeof window & { __xbotDrop?: DataTransfer }).__xbotDrop = transfer;
  });
  await expect(page.getByText("Drop files to attach", { exact: true })).toBeVisible();
  await page.evaluate(() => {
    const holder = window as typeof window & { __xbotDrop?: DataTransfer };
    document.dispatchEvent(new DragEvent("drop", { bubbles: true, cancelable: true, dataTransfer: holder.__xbotDrop }));
    delete holder.__xbotDrop;
  });
  await expect(page.locator('.composer-image[title="drop.txt"]')).toBeVisible();
  const messageRequest = page.waitForRequest((request) => request.method() === "POST" && request.url().endsWith("/messages"));
  await page.getByRole("button", { name: "Send" }).click();
  expect((await messageRequest).postDataJSON()).toMatchObject({
    attachments: [{ media_type: "text/plain", name: "drop.txt" }],
  });
});

test("regenerates the last turn through the authoritative history endpoint", async ({ page }) => {
  await openDemoSession(page);
  const regenerate = page.waitForRequest((request) => (
    request.method() === "POST" && request.url().endsWith("/history/regenerate")
  ));
  await page.getByRole("button", { name: "Regenerate response" }).click();
  await regenerate;
  const transcript = page.locator(".timeline .markdown-body");
  await expect(transcript.filter({ hasText: "Regenerated from the persisted input." })).toHaveCount(1);
  await expect(transcript.filter({ hasText: "I will inspect the public SDK surface." })).toHaveCount(0);
  await expect(transcript.filter({ hasText: "Inspect API boundaries" })).toHaveCount(1);
});

test("branches from the finalized assistant action strip", async ({ page }) => {
  await openDemoSession(page);
  const branch = page.getByRole("button", { name: "Branch into a new conversation" });
  await expect(branch).toHaveCount(1);
  await expect(branch).not.toHaveAttribute("aria-disabled", "true");
  const forkRequest = page.waitForRequest((request) => (
    request.method() === "POST" && request.url().endsWith("/sessions/demo-session/fork")
  ));
  await branch.click();
  await forkRequest;
  await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
});

test("does not rebuild history when a read-only command follows a turn", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Inspect the current state");
  await composer.press("Enter");
  await expect(page.getByText("The Web client remains behind the typed v3 API.", { exact: true })).toBeVisible();
  await expect(page.getByRole("status", { name: "Session usage" })).toContainText("2 turns · 2 steps");
  const resourceReads: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() === "GET" && !path.endsWith("/events")) resourceReads.push(path);
  });
  await composer.fill("/status");
  await composer.press("Enter");
  await expect(page.getByRole("region", { name: "/status result" })).toBeVisible();
  expect(resourceReads).toEqual([]);
});

test("contains long command output in a collapsible result panel", async ({ page }, testInfo) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("/diagnostics");
  await composer.press("Enter");
  const result = page.getByRole("region", { name: "/diagnostics result" });
  const output = result.locator("pre");
  await expect(result).toContainText("120 lines");
  await expect(output).toHaveCount(0);
  await result.getByRole("button", { name: /diagnostics/i }).click();
  await expect(output).toBeVisible();
  expect(await output.evaluate((element) => element.scrollHeight > element.clientHeight)).toBe(true);
  await page.screenshot({ path: testInfo.outputPath("command-output.png"), fullPage: true });
  await result.getByRole("button", { name: /diagnostics/i }).click();
  await expect(output).toHaveCount(0);
  await expect(page.locator(".notice-row")).toHaveCount(0);
});

test("keeps the complete long tool output in a scrollable block", async ({ page }, testInfo) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Long tool output");
  await composer.press("Enter");

  await page.getByText("shell", { exact: true }).click();
  const details = page.locator(".tool-details");
  await expect(page.getByRole("button", { name: "Close details" })).toHaveCount(0);
  const command = details.locator(".tool-command-argument pre");
  await expect(command).toBeVisible();
  expect(await command.textContent()).toBe(exampleHeredoc);
  await expect(details).toContainText("line-20");
  const output = details.locator("pre").last();
  await expect(output).toBeVisible();
  expect(await output.evaluate((element) => element.scrollHeight > element.clientHeight)).toBe(true);
  await details.screenshot({ path: testInfo.outputPath("shell-tool.png") });
});

test("submits discovered prompt commands through the message stream", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  const messageRequest = page.waitForRequest((request) => (
    request.method() === "POST" && request.url().endsWith("/messages")
  ));
  await composer.fill("/review API boundaries");
  await composer.press("Enter");
  expect((await messageRequest).postDataJSON()).toMatchObject({ content: "/review API boundaries" });
  await expect(page.getByText("The Web client remains behind the typed v3 API.", { exact: true })).toBeVisible();
});

test("uses client commands to resume a session with an explicit workspace", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  const openRequest = page.waitForRequest((request) => {
    if (request.method() !== "POST" || !request.url().endsWith("/sessions")) return false;
    return request.postDataJSON().session_id === "history-session";
  });
  await composer.fill('/session history-session "/workspace/override"');
  await composer.press("Enter");
  expect((await openRequest).postDataJSON()).toMatchObject({
    session_id: "history-session",
    thread_id: "history-main",
    workspace_root: "/workspace/override",
    mode: "resume",
  });
  if ((page.viewportSize()?.width || 0) <= 580) {
    await page.getByRole("button", { name: "Runtime settings" }).click();
    await expect(page.locator(".mobile-runtime-workspace")).toContainText("/workspace/override");
  } else {
    await expect(page.getByTitle("/workspace/override")).toBeVisible();
  }
  await expect(page.getByText("A persisted answer from history.", { exact: true })).toBeVisible();
});

test("forks through the native session API and opens the new session", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  const forkRequest = page.waitForRequest((request) => (
    request.method() === "POST" && request.url().endsWith("/sessions/demo-session/fork")
  ));
  const openRequest = page.waitForRequest((request) => (
    request.method() === "POST"
    && request.url().endsWith("/sessions")
    && request.postDataJSON().session_id === "fork-session"
  ));
  await composer.fill("/fork");
  await composer.press("Enter");
  await forkRequest;
  expect((await openRequest).postDataJSON()).toMatchObject({ session_id: "fork-session", mode: "resume" });
  await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
});

test("forks a session from its sidebar action menu", async ({ page }) => {
  await openDemoSession(page);
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  const forkRequest = page.waitForRequest((request) => (
    request.method() === "POST" && request.url().endsWith("/sessions/history-session/fork")
  ));
  await page.getByRole("button", { name: "More actions for Historical review" }).click();
  await page.getByRole("menuitem", { name: "Fork" }).click();
  await forkRequest;
  await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
});

test("deletes a persisted session from its sidebar action menu", async ({ page }) => {
  await openDemoSession(page);
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByRole("button", { name: "More actions for Historical review" }).click();
  await page.getByRole("menuitem", { name: "Delete" }).click();
  const dialog = page.getByRole("dialog", { name: "Delete this session?" });
  await expect(dialog).toContainText("history, artifacts, and plugin state will be permanently deleted");
  const deleteRequest = page.waitForRequest((request) => (
    request.method() === "DELETE" && request.url().endsWith("/sessions/history-session")
  ));
  await dialog.getByRole("button", { name: "Delete session" }).click();
  await deleteRequest;
  await expect(page.getByTitle("history-session")).toHaveCount(0);
});

test("detaches the workbench after deleting the current session", async ({ page }) => {
  await openDemoSession(page);
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByRole("button", { name: "More actions for Demo session" }).click();
  await page.getByRole("menuitem", { name: "Delete" }).click();
  await page.getByRole("dialog", { name: "Delete this session?" }).getByRole("button", { name: "Delete session" }).click();
  await expect(page.getByText("Choose a workspace to start a session", { exact: true })).toBeVisible();
  await expect(page.getByRole("textbox", { name: "Message XBot" })).toBeDisabled();
});

test("confirms clear history in the application and replaces the transcript", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("/clear");
  await composer.press("Enter");
  const dialog = page.getByRole("dialog", { name: "Clear this thread?" });
  await expect(dialog).toContainText("artifacts, and plugin state are preserved");
  await dialog.getByRole("button", { name: "Clear history" }).click();
  await expect(page.locator(".message-block, .tool-block")).toHaveCount(0);
  await expect(dialog).toBeHidden();
});

test("switches away from a running session and replays its result on return", async ({ page }) => {
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Hold this turn open");
  await composer.press("Enter");
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByTitle("history-session").click();
  await expect(page.getByText("Review the persisted workspace", { exact: true })).toBeVisible();
  await expect(page.locator(".ui-notification")).toHaveCount(0);
  const historyRequest = page.waitForRequest((request) => (
    request.method() === "POST"
    && request.url().endsWith("/sessions/history-session/threads/history-main/messages")
  ));
  await composer.fill("Continue this session independently");
  await composer.press("Enter");
  expect((await historyRequest).postDataJSON().delivery).toBeUndefined();
  await page.waitForTimeout(500);
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByTitle("demo-session").click();
  await expect(page.getByText("The delayed turn completed.", { exact: true })).toBeVisible();
});

test("selects a new-session workspace with the directory browser", async ({ page }) => {
  await page.getByRole("main").getByRole("button", { name: "Choose workspace" }).click();
  const create = page.getByRole("dialog", { name: "New workspace" });
  await create.getByRole("button", { name: "Browse folders" }).click();
  const browser = page.getByRole("dialog", { name: "Select Workspace Directory" });
  await browser.getByRole("list", { name: "Folders", exact: true }).getByRole("button", { name: "src", exact: true }).click();
  await expect(browser.getByRole("button", { name: "components", exact: true })).toBeVisible();
  await browser.getByRole("button", { name: "Open", exact: true }).click();
  await expect(page.getByRole("dialog", { name: "New workspace" }).getByLabel("Workspace path")).toHaveValue("/workspace/XBot/src");
});

test("does not navigate away while a server command is active", async ({ page }) => {
  await openDemoSession(page);
  let releaseCommand!: () => void;
  const commandGate = new Promise<void>((resolve) => {
    releaseCommand = resolve;
  });
  await page.route("**/commands", async (route) => {
    const request = route.request();
    if (request.method() === "POST" && request.postDataJSON().raw === "/diagnostics") {
      await commandGate;
    }
    await route.fallback();
  });
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("/diagnostics");
  await composer.press("Enter");
  await expect(page.getByText("Running /diagnostics", { exact: true })).toBeVisible();
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByTitle("history-session").click();
  await expect(page.locator(".ui-notification")).toHaveText(/Wait for the active command before switching sessions/);
  await expect(page.getByText("Inspect API boundaries", { exact: true })).toBeVisible();
  releaseCommand();
  await expect(page.getByRole("region", { name: "/diagnostics result" })).toBeVisible();
});

test("manages the authoritative DSh queue while a turn is running", async ({ page }, testInfo) => {
  const interrupts: string[] = [];
  page.on("request", (request) => {
    if (request.url().endsWith("/interrupt")) interrupts.push(request.url());
  });
  await openDemoSession(page);
  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await composer.fill("Hold queue turn");
  await composer.press("Enter");
  await expect(page.getByRole("button", { name: "Interrupt" })).toBeVisible();

  await composer.fill("Queued follow-up");
  await composer.press("Tab");
  const dock = page.getByRole("region", { name: "Queued messages" });
  await expect(dock).toContainText("Queued follow-up");
  await dock.getByRole("button", { name: "Edit queued message" }).click();
  const editor = dock.getByRole("textbox", { name: "Edit queued message" });
  await editor.press("Escape");
  await expect(dock).toContainText("Queued follow-up");
  expect(interrupts).toEqual([]);
  await dock.getByRole("button", { name: "Edit queued message" }).click();
  await editor.fill("Edited follow-up");
  await editor.press("Shift+Enter");
  await editor.pressSequentially("second line");
  await expect(editor).toHaveValue("Edited follow-up\nsecond line");
  await dock.getByRole("button", { name: "Save queued message" }).click();
  await expect(dock).toContainText("Edited follow-up");
  await dock.getByRole("button", { name: "Send at next step" }).click();
  await expect(dock).toContainText("Next step");
  await page.screenshot({ path: testInfo.outputPath("queue-dock.png"), fullPage: true });
  await dock.getByRole("button", { name: "Remove queued message" }).click();
  await expect(dock).toBeHidden();
  await expect(page.getByText("The delayed turn completed.", { exact: true })).toBeVisible();
});

test("mobile sidebar closes with Escape and returns focus", async ({ page }) => {
  test.skip((page.viewportSize()?.width || 0) > 760, "the desktop sidebar stays visible");
  const opener = page.getByRole("button", { name: "Open sessions" });
  await expect(page.getByRole("navigation", { name: "Sessions" })).toBeHidden();
  await opener.click();
  await expect(page.getByRole("navigation", { name: "Sessions" })).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("navigation", { name: "Sessions" })).toBeHidden();
  await expect(opener).toBeFocused();
});

test("keeps a long history bounded while allowing older messages", async ({ page }) => {
  await openLongSession(page);
  await expect(page.locator(".message-block")).toHaveCount(160);
  await expect(page.getByRole("button", { name: "Older messages" })).toBeVisible();
  await page.getByRole("button", { name: "Older messages" }).click();
  await expect(page.locator(".message-block")).toHaveCount(160);
  await expect(page.getByText("Historical message 1", { exact: true })).toBeVisible();
});

async function openDemoSession(page: Page) {
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByTitle("demo-session").click();
  await expect(page.getByRole("textbox", { name: "Message XBot" })).toBeVisible();
}

async function openLongSession(page: Page) {
  if ((page.viewportSize()?.width || 0) <= 820) {
    await page.getByRole("button", { name: "Open sessions" }).click();
  }
  await page.getByTitle("long-session").click();
  await expect(page.getByRole("textbox", { name: "Message XBot" })).toBeVisible();
}

async function mockProtocol(page: Page) {
  let demoMessageCount = 3;
  const deletedSessions = new Set<string>();
  const removedWorkspaces = new Set<string>();
  const workspaces = [workspace("ws-xbot", "/workspace/XBot", "XBot"), workspace("ws-history", "/workspace/history", "History")];
  const sessionOrder = ["demo-session", "second-session", "history-session", "long-session"];
  let demoSessionTitle = "Demo session";
  let regenerated = false;
  let cleared = false;
  let pluginConfigRevision = "plugin-config-rev-1";
  let pluginConfig = { automatic: true };
  const archivedSessions = new Set<string>();
  let pendingPermission: JsonObject | null = null;
  let stats = sessionStats(1);
  let pendingInputs: Array<{
    message_id: string;
    content: string;
    target: "next-turn" | "next-step" | "steer";
    media_count: number;
    artifact_count: number;
  }> = [];
  const runtimeEvents = new Map<string, ServerEvent[]>();
  const publishRuntime = (
    sessionId: string,
    threadId: string,
    requestId: string,
    events: RuntimeEvent[],
  ) => {
    const key = `${sessionId}/${threadId}`;
    const published = runtimeEvents.get(key) || [];
    for (const event of events) published.push({
      protocol_version: "xbotv2.v3", session_id: sessionId, thread_id: threadId,
      scope: event.kind === "queue_updated" ? { kind: "session" } : { kind: "turn", turn_id: requestId },
      sequence: published.length + 1,
      ...event,
    });
    runtimeEvents.set(key, published);
  };
  const workspaceHasSession = (workspaceId: string, sessionId: string) => (
    workspaceId === "ws-xbot" && ["demo-session", "second-session", "new-session"].includes(sessionId)
    || workspaceId === "ws-history" && sessionId === "history-session"
  );
  const sessionPage = (ids: string[]) => ({
    sessions: ids.filter((id) => !deletedSessions.has(id)).map((sessionId) => {
      const thread = threadSummary(sessionId, "agent", demoMessageCount);
      return {
        session_id: sessionId, title: sessionId === "demo-session" ? demoSessionTitle : thread.title,
        workspace_root: thread.workspace_root, status: "inactive", active_threads: 0,
        thread_count: 1, blank: thread.message_count === 0,
      };
    }),
    archived_session_ids: ids.filter((id) => archivedSessions.has(id)),
    previous_cursor: null, next_cursor: null, event_cursor: 0,
  });
  await page.route((url) => url.pathname.startsWith("/api/"), async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname.replace(/^\/api/, "");
    const method = request.method();
    const routeSessionId = path.match(/^\/sessions\/([^/]+)/)?.[1] || "";
    const routeThreadId = path.match(/\/threads\/([^/]+)/)?.[1] || "";

    if (path === "/hello") return json(route, { server_name: "xbotv2", protocol_version: "xbotv2.v3" });
    if (path === "/directories" && method === "GET") {
      const directory = url.searchParams.get("path") || "/workspace/XBot";
      const entries = directory === "/workspace/XBot"
        ? ["src", "tests"]
        : directory === "/workspace/XBot/src" ? ["components"] : [];
      return json(route, {
        path: directory,
        parent: directory === "/" ? null : directory.slice(0, directory.lastIndexOf("/")) || "/",
        home: "/home/test",
        separator: "/",
        entries: entries.map((name) => ({ name, path: `${directory}/${name}`, hidden: false })),
        truncated: false,
      });
    }
    if (path === "/providers") return json(route, {
      default: "minimax",
      providers: [{
        name: "minimax",
        provider: "anthropic",
        default_model: "Minimax-M3",
        models: [{
          model: "Minimax-M3",
          max_context_tokens: 32768,
          max_output_tokens: 8192,
          reasoning_effort: "high",
          effort: ["low", "high"],
          thinking: "high",
          input_modalities: ["text", "image"],
        }],
      }],
    });
    if (path === "/sessions/demo-session/threads/agent/plugin-config" && method === "GET") {
      return json(route, {
        scope: url.searchParams.get("scope") || "workspace",
        workspace_root: "/workspace/XBot",
        revision: pluginConfigRevision,
        applies_to: "new_sessions",
        plugins: [
          {
            plugin_id: "compact", name: "compact", editable: true,
            config_schema: { type: "object", properties: { automatic: { type: "boolean" } } },
            scope_config: pluginConfig, effective_config: pluginConfig, unavailable_reason: null,
          },
          {
            plugin_id: "llm", name: "llm", editable: false, config_schema: null,
            scope_config: {}, effective_config: {}, unavailable_reason: "No producer schema declared",
          },
        ],
      });
    }
    if (path === "/sessions/demo-session/threads/agent/plugin-config/compact" && method === "PATCH") {
      const body = request.postDataJSON() as { revision: string; config: { automatic: boolean } };
      pluginConfig = body.config;
      pluginConfigRevision = "plugin-config-rev-2";
      return json(route, {
        scope: url.searchParams.get("scope") || "workspace",
        workspace_root: "/workspace/XBot", revision: pluginConfigRevision,
        applies_to: "new_sessions",
        plugins: [{
          plugin_id: "compact", name: "compact", editable: true,
          config_schema: { type: "object", properties: { automatic: { type: "boolean" } } },
          scope_config: pluginConfig, effective_config: pluginConfig, unavailable_reason: null,
        }],
      });
    }
    if (path === "/workspaces" && method === "GET") return json(route, {
      items: workspaces.filter((item) => !removedWorkspaces.has(item.workspace_id)).map((item) => ({
        ...item, session_count: sessionOrder.filter((id) => !deletedSessions.has(id) && workspaceHasSession(item.workspace_id, id)).length,
      })),
      previous_cursor: null, next_cursor: null, event_cursor: 0,
    });
    if (path === "/workspaces" && method === "POST") {
      const directory = String(request.postDataJSON().path);
      const existing = workspaces.find((item) => item.path === directory);
      if (existing) return json(route, { workspace: existing, created: false });
      const created = workspace("ws-new", directory, directory.split("/").at(-1) || directory);
      workspaces.push(created);
      return json(route, { workspace: created, created: true });
    }
    if (path === "/workspaces/archived-sessions" && method === "GET") return json(route, sessionPage([...archivedSessions]));
    const workspaceSessions = path.match(/^\/workspaces\/([^/]+)\/sessions$/);
    if (workspaceSessions && method === "GET") {
      return json(route, sessionPage(sessionOrder.filter((id) => workspaceHasSession(workspaceSessions[1], id))));
    }
    if (path === "/workspaces/ws-xbot" && method === "PATCH") {
      const item = workspaces.find((workspace) => workspace.workspace_id === "ws-xbot")!;
      item.title = String(request.postDataJSON().title);
      return json(route, { workspace: item });
    }
    if (path === "/workspaces/ws-xbot" && method === "DELETE") {
      removedWorkspaces.add("ws-xbot");
      return json(route, { workspace_id: "ws-xbot", status: "deleted" });
    }
    const order = path.match(/^\/workspaces\/([^/]+)\/order$/);
    if (order && method === "POST") {
      const [, id] = order;
      const { before_workspace_id: before } = request.postDataJSON();
      const [moving] = workspaces.splice(workspaces.findIndex((item) => item.workspace_id === id), 1);
      const index = before === null ? workspaces.length : workspaces.findIndex((item) => item.workspace_id === before);
      workspaces.splice(index, 0, moving);
      return json(route, { workspace_id: id, before_workspace_id: before });
    }
    const sessionReorder = path.match(/^\/workspaces\/ws-xbot\/sessions\/([^/]+)\/order$/);
    if (sessionReorder && method === "POST") {
      const [, id] = sessionReorder;
      const before = request.postDataJSON().before_session_id as string | null;
      sessionOrder.splice(sessionOrder.indexOf(id), 1);
      sessionOrder.splice(before === null ? sessionOrder.length : sessionOrder.indexOf(before), 0, id);
      return json(route, { workspace: workspaces.find((item) => item.workspace_id === "ws-xbot") });
    }
    if (path === "/sessions" && method === "GET") return json(route, sessionPage(sessionOrder));
    if (path === "/sessions/demo-session" && method === "PATCH") {
      demoSessionTitle = String(request.postDataJSON().title);
      return json(route, { session_id: "demo-session", title: demoSessionTitle, workspace_root: "/workspace/XBot", status: "active", active_threads: 1, thread_count: 1, blank: false });
    }
    if (path === "/sessions/demo-session/archive" && method === "PUT") {
      archivedSessions.add("demo-session");
      return json(route, { session_id: "demo-session", archived: true });
    }
    if (path === "/sessions/demo-session/archive" && method === "DELETE") {
      archivedSessions.delete("demo-session");
      return json(route, { session_id: "demo-session", archived: false });
    }
    if (/^\/sessions\/[^/]+$/.test(path) && method === "DELETE") {
      const sessionId = path.split("/")[2];
      deletedSessions.add(sessionId);
      return json(route, { session_id: sessionId, status: "deleted" });
    }
    if (path === "/sessions" && method === "POST") {
      const payload = request.postDataJSON();
      const sessionId = String(payload.session_id || "new-session");
      const threadId = String(payload.thread_id || "agent");
      const pending = sessionId === "demo-session" && pendingPermission ? [pendingPermission] : [];
      if (sessionId === "new-session" && !sessionOrder.includes(sessionId)) sessionOrder.push(sessionId);
      const cursor = pending.length ? runtimeEvents.get(`${sessionId}/${threadId}`)?.length ?? 0 : 0;
      return json(route, { data: openedThread(sessionId, threadId, String(payload.workspace_root || ""), pendingInputs, pending, cursor) });
    }
    if (path === "/sessions/demo-session/threads" && method === "POST") {
      return json(route, { data: openedThread("demo-session", "subagent-research", "", []) });
    }
    const threadPath = path.match(/^\/sessions\/([^/]+)\/threads(?:\/([^/]+))?$/);
    if (threadPath && method === "GET") {
      const [, sessionId, threadId] = threadPath;
      if (threadId) return json(route, { ...threadSummary(sessionId, threadId, demoMessageCount), session_stats: stats });
      const main = sessionId === "history-session" ? "history-main" : sessionId === "long-session" ? "long-main" : "agent";
      const threads = [threadSummary(sessionId, main, demoMessageCount)];
      if (sessionId === "demo-session" && url.searchParams.get("kind") !== "main") {
        threads.push(threadSummary(sessionId, "subagent-research", demoMessageCount));
      }
      return json(route, { session_id: sessionId, threads, previous_cursor: null, next_cursor: null });
    }
    if (path === "/sessions/demo-session/fork" && method === "POST") return json(route, {
      session_id: "fork-session",
      source_session_id: "demo-session",
    });
    if (path === "/sessions/history-session/fork" && method === "POST") return json(route, {
      session_id: "fork-session",
      source_session_id: "history-session",
    });
    if (path.endsWith("/agents")) return json(route, {
      active: "default",
      agents: [{ name: "default", description: "Primary Agent", mode: "primary", provider: "", model: "", context_window: 32000 }],
    });
    if (path.endsWith("/commands") && method === "GET") return json(route, {
      commands: [
        { name: "status", slash: "/status", kind: "server", description: "Show session status", usage: "/status", examples: [], parameters: {} },
        { name: "diagnostics", slash: "/diagnostics", kind: "server", description: "Show runtime diagnostics", usage: "/diagnostics", examples: [], parameters: {} },
        { name: "review", slash: "/review", kind: "prompt", description: "Review the workspace", usage: "/review [focus]", examples: [], parameters: {} },
      ],
    });
    if (path.endsWith("/commands") && method === "POST") {
      const command = String(request.postDataJSON().raw).replace(/^\//, "");
      return json(route, {
        type: "command_result",
        data: {
          command,
          status: "ok",
          effects: [],
          message: command === "diagnostics"
            ? Array.from({ length: 120 }, (_, index) => `diagnostic ${index + 1}`).join("\n")
            : "session_id=demo-session thread_id=agent",
        },
      });
    }
    if (path.endsWith("/trajectory") && method === "GET") {
      const sessionId = path.split("/")[2];
      const threadId = path.split("/")[4];
      const all = cleared && sessionId === "demo-session" ? [] : trajectoryMessages(sessionId, threadId, regenerated);
      const end = Number(url.searchParams.get("before") || url.searchParams.get("cursor") || all.length + 1);
      const limit = Number(url.searchParams.get("limit") || 160);
      const page = all.filter((item) => item.position < end).slice(-limit);
      const older = page.length && page[0].position > 1 ? String(page[0].position) : null;
      return json(route, { page: { items: page, older_cursor: older, newer_cursor: null }, newest_position: all.length });
    }
    if (path.endsWith("/history/clear") && method === "POST") {
      demoMessageCount = 0;
      cleared = true;
      return json(route, { messages: [] });
    }
    if (path.endsWith("/history/regenerate") && method === "POST") {
      regenerated = true;
      demoMessageCount = 2;
      const { request_id: requestId } = request.postDataJSON();
      const input = { kind: "human_input", id: "regen-user", content: "Inspect API boundaries", media: [], artifacts: [] };
      publishRuntime(routeSessionId, routeThreadId, requestId, [
        { kind: "history_updated", payload: { operation: "regenerate", mutation: {
          removed_turns: 1,
          history: { items: [], older_cursor: null, newer_cursor: null },
          stats: sessionStats(0),
        } } },
        { kind: "turn_started", payload: { turn: 1 } },
        { kind: "message", payload: input },
        completedAssistant("regen-answer", "Regenerated from the persisted input."),
        finishedTurn(1),
      ]);
      return route.fulfill({ status: 202 });
    }
    if (path.endsWith("/todos") && method === "GET") return json(route, {
      version: 0, next_id: 1, tasks: [], edges: [], completed_prerequisites: [], completed_count: 0,
    });
    if (path.endsWith("/jobs") && method === "GET") return json(route, {
      session_id: routeSessionId, thread_id: path.split("/")[4],
      jobs: [{ id: "agent-1", kind: "agent", label: "Explorer: inspect protocol boundaries", state: "running", elapsed_ms: 0, summary: "Inspecting protocol models and client boundaries..." }],
    });
    if (path.endsWith("/events")) {
      const after = Number(url.searchParams.get("after") || 0);
      return runtimeSse(route, (runtimeEvents.get(`${routeSessionId}/${routeThreadId}`) || [])
        .filter((event) => event.sequence > after));
    }
    const queueMatch = path.match(/^\/sessions\/[^/]+\/threads\/[^/]+\/queue\/([^/]+)$/);
    if (queueMatch && method === "PATCH") {
      const messageId = decodeURIComponent(queueMatch[1]);
      const payload = request.postDataJSON() as { action: "edit" | "remove" | "steer" | "next-step"; content?: string };
      if (payload.action === "remove") pendingInputs = pendingInputs.filter((item) => item.message_id !== messageId);
      else pendingInputs = pendingInputs.map((item) => item.message_id !== messageId ? item : {
        ...item,
        content: payload.action === "edit" ? String(payload.content || "") : item.content,
        target: payload.action === "steer" || payload.action === "next-step" ? payload.action : item.target,
      });
      publishRuntime(routeSessionId, routeThreadId, messageId, [{ kind: "queue_updated", payload: { items: pendingInputs } }]);
      return json(route, { items: pendingInputs });
    }
    if (path.endsWith("/messages") && method === "POST") {
      const payload = request.postDataJSON();
      const content = String(payload.content || "");
      const requestId = String(payload.request_id || "request-1");
      if (payload.delivery === "queue") {
        pendingInputs.push({
          message_id: requestId,
          content,
          target: "next-turn",
          media_count: Array.isArray(payload.media) ? payload.media.length : 0,
          artifact_count: Array.isArray(payload.attachments) ? payload.attachments.length : 0,
        });
        publishRuntime(routeSessionId, routeThreadId, requestId, [{ kind: "queue_updated", payload: { items: pendingInputs } }]);
        return route.fulfill({ status: 204 });
      }
      const publish = (...events: RuntimeEvent[]) => publishRuntime(routeSessionId, routeThreadId, requestId, events);
      publish({ kind: "turn_started", payload: { turn: 2 } });
      if (content.startsWith("Hold")) {
        const delay = content.startsWith("Hold queue") ? 1600 : 400;
        setTimeout(() => {
          publish(completedAssistant("delayed-answer", "The delayed turn completed."), finishedTurn(2));
        }, delay);
      } else if (content.startsWith("Write")) {
        pendingPermission = {
          kind: "permission_request", interaction_id: "permission-1", source: "tool",
          subject: { kind: "tool", tool_call: toolCall("call-write", "write", { path: "report.md" }) },
          reason: "Write the requested report", approval_kind: "permission", resume_supported: true,
        };
        publish({ kind: "permission_request", payload: pendingPermission });
      } else if (content.startsWith("Plan")) {
        const tasks = [
          { id: "1", subject: "Inspect the bug", status: "completed", blocks: [], blockedBy: [] },
          { id: "2", subject: "Verify the fix", status: "in_progress", activeForm: "Verifying the fix", blocks: [], blockedBy: [] },
        ];
        const call = toolCall("todo-1", "task_update", { task_id: "2", status: "in_progress" });
        publish(
          startedTool(call),
          completedTool(call, "Updated task #2: in_progress", { kind: "todo_snapshot", schema_version: 2, next_id: 3, tasks }),
          completedAssistant("plan-answer", "I will work through the checklist."),
          finishedTurn(2),
        );
      } else if (content.startsWith("Long tool")) {
        const output = Array.from({ length: 40 }, (_, index) => `line-${index}`).join("\n");
        const call = toolCall("shell-long", "shell", { command: exampleHeredoc });
        publish(
          startedTool(call), completedTool(call, output),
          completedAssistant("shell-answer", "Long output inspected."),
          finishedTurn(2),
        );
      } else if (content.startsWith("Edit file")) {
        const replacement = Array.from({ length: 20 }, (_, index) => `replacement-${index}`).join("\n");
        const call = toolCall("edit-long", "edit", {
          mode: "replace", path: "src/app.py", old_text: "old implementation", new_text: replacement,
        });
        publish(
          startedTool(call),
          completedTool(call, "Updated src/app.py", { changed: true, resolved_path: "/workspace/XBot/src/app.py" }, [{
            id: "tool_results/edit-report.txt", kind: "tool_results", media_type: "text/plain", name: "edit-report.txt",
            size: 1536, sha256: "mock-sha256",
          }]),
          completedAssistant("edit-answer", "The file was updated."),
          finishedTurn(2),
        );
      } else {
        const content = "The Web client remains behind the typed v3 API.";
        const reasoning = "I am checking the public resources.";
        demoMessageCount += 2;
        stats = sessionStats(2);
        publish(
          { kind: "assistant_reasoning_delta", payload: { text: reasoning } },
          { kind: "assistant_text_delta", payload: { text: content } },
          completedAssistant("review-answer", content, reasoning),
          { kind: "usage_updated", payload: { snapshot: usage(1080, 290, 1200) } },
          finishedTurn(2),
        );
      }
      return route.fulfill({ status: 202 });
    }
    if (path.endsWith("/interactions/permission-response") && method === "POST") {
      const body = request.postDataJSON();
      if (body.request_id !== pendingPermission?.interaction_id) return json(route, { code: "invalid_request" }, 400);
      pendingPermission = null;
      const response = {
        kind: "permission_response_recorded",
        interaction_id: body.request_id,
        approval: body.decision === "allow" ? { kind: "allowed", scope: body.scope, reviewer: "human" } : { kind: "denied", reason: "Rejected" },
        pending_ids: [],
      };
      publishRuntime(routeSessionId, routeThreadId, "approval-turn", [{ kind: response.kind, payload: response }, finishedTurn(2)]);
      return json(route, response);
    }
    return json(route, { code: "not_mocked", message: `${method} ${path}` }, 404);
  });
}

function workspace(workspace_id: string, path: string, title: string) {
  return { workspace_id, path, title, session_count: 0, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" };
}

function sessionStats(turns: number): SessionStatsData {
  return {
    turns, steps: turns, llm_ms: turns * 1000, tool_ms: turns * 300,
    ttft_ms: turns * 200, ttft_steps: turns, decode_ms: turns * 800, decode_tokens: turns * 200,
  };
}

function threadSummary(sessionId: string, threadId: string, demoMessageCount: number) {
  const child = threadId === "subagent-research";
  const history = sessionId === "history-session";
  const long = sessionId === "long-session";
  const blank = sessionId === "second-session" || sessionId === "new-session";
  return {
    session_id: sessionId, thread_id: threadId, status: "active", kind: child ? "subagent" : "main",
    turn_status: "idle", parent_thread_id: child ? "agent" : "", agent: child ? "researcher" : "default",
    provider: "minimax", model: "Minimax-M3", model_mode: "high", context_window: 32000,
    message_count: blank ? 0 : history ? 2 : long ? 200 : demoMessageCount,
    usage: usage(), session_stats: sessionStats(blank ? 0 : 1),
    pending_interactions: [], status_slots: { goal: "active" },
    workspace_root: history ? "/workspace/history" : long ? "/workspace/long" : "/workspace/XBot",
    title: history ? "Historical review" : long ? "Long history" : sessionId === "second-session" ? "Second session" : blank ? "New session" : "Demo session",
  };
}

function openedThread(sessionId: string, threadId: string, workspace: string, pendingInputs: unknown[], pendingInteractions: JsonObject[] = [], eventCursor = 0) {
  const summary = threadSummary(sessionId, threadId, 3);
  return {
    key: { session_id: sessionId, thread_id: threadId },
    metadata: {
      title: summary.title, workspace_root: workspace || summary.workspace_root,
      parent_thread_id: summary.parent_thread_id,
      runtime_selection: { agent_name: summary.agent, model: {
        route: { provider: summary.provider, model: summary.model },
        generation: { mode: { kind: "reasoning", effort: "high" } }, context_window: summary.context_window,
      } },
    },
    usage: usage(), status_slots: summary.status_slots, event_cursor: eventCursor,
    history: { items: [], older_cursor: null, newer_cursor: null },
    pending_inputs: pendingInputs, pending_interactions: pendingInteractions,
  };
}

function trajectoryMessages(sessionId: string, threadId: string, regenerated: boolean) {
  const human = (id: string, content: string) => ({ kind: "human_input", id, parts: [{ kind: "text", text: content }], artifacts: [] });
  const assistant = (id: string, content: string, reasoning = "", calls: ToolCall[] = []) => ({
    kind: "assistant", id, parts: [{ kind: "text", text: content }, { kind: "reasoning", text: reasoning }, ...calls],
    exchange: { timing: { total_ms: 0, first_delta_ms: null }, stop: { kind: "completed" } },
  });
  let messages: object[];
  if (threadId === "subagent-research") {
    messages = [human("child-user", "Inspect persistence"), assistant("child-answer", "Subagent inspected the persistence boundary.")];
  } else if (sessionId === "second-session" || sessionId === "new-session") {
    messages = [];
  } else if (sessionId === "history-session") {
    messages = [human("history-user", "Review the persisted workspace"), assistant("history-answer", "A persisted answer from history.", "I checked the persisted context.")];
  } else if (sessionId === "long-session") {
    messages = Array.from({ length: 100 }, (_, i) => [human(`user-${i}`, `Historical message ${i + 1}`), assistant(`answer-${i}`, `Historical answer ${i + 1}`)]).flat();
  } else if (regenerated && sessionId === "demo-session") {
    messages = [human("regen-user", "Inspect API boundaries"), assistant("regen-answer", "Regenerated from the persisted input.")];
  } else {
    const call = toolCall("call-read", "filesystem_read", { path: "docs/sdk.md" });
    messages = [
      human("demo-user", "Inspect API boundaries"),
      assistant("demo-answer", "I will inspect the public SDK surface.", "", [call]),
      toolRecord(call, "Protocol v3 is the source contract."),
    ];
  }
  return messages.map((message, index) => ({ kind: "message_appended", position: index + 1, message }));
}

function usage(input = 800, output = 200, context = input) {
  return {
    total_counters: { input, output, cache_read: 0, cache_create: 0, prompt_cache_write: 0 },
    latest_turn_observation: { estimated_input_tokens: input, observed_context: { kind: "provider_measured", tokens: context } },
  };
}

type RuntimeEvent = Pick<ServerEvent, "kind" | "payload">;

function toolCall(id: string, name: string, args: JsonObject): ToolCall {
  return { type: "tool_call", id, name, args };
}

function toolRecord(call: ToolCall, text: string, structured: JsonObject | null = null, artifacts: ArtifactRef[] = []): ConversationRecord {
  return {
    kind: "tool", id: `tool-${call.id}`, call: { id: call.id, name: call.name },
    outcome: { kind: "succeeded", output: { parts: [{ kind: "text", text }], structured, artifacts } },
    timing: { duration_ms: 0 },
  };
}

function startedTool(call: ToolCall): RuntimeEvent {
  return { kind: "tool_calls_started", payload: { calls: [{ call, category: "builtin" }] } };
}

function completedTool(call: ToolCall, text: string, structured: JsonObject | null = null, artifacts: ArtifactRef[] = []): RuntimeEvent {
  return { kind: "tool_completed", payload: toolRecord(call, text, structured, artifacts) };
}

function completedAssistant(id: string, content: string, reasoning = ""): RuntimeEvent {
  const message: ConversationRecord = {
    kind: "assistant", id, content, reasoning, tool_calls: [],
    timing: { total_ms: 0, first_delta_ms: null }, stop: { kind: "completed" },
  };
  return { kind: "assistant_completed", payload: message };
}

function finishedTurn(turn: number): RuntimeEvent {
  return { kind: "turn_ended", payload: { turn, outcome: { kind: "finished", stop_reason: "completed" }, duration_ms: 1000 } };
}

function json(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: "application/json", body: JSON.stringify(body) });
}

function runtimeSse(route: Route, events: ServerEvent[]) {
  const body = events.map((event) => (
    `event: ${event.kind}\nid: ${event.sequence}\ndata: ${JSON.stringify(event)}\n\n`
  )).join("");
  return route.fulfill({ status: 200, contentType: "text/event-stream", body });
}
