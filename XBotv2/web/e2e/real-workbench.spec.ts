import { expect, test } from "@playwright/test";

test("real service: stream, tool, media and resume", async ({ page }) => {
  await page.goto("/");
  await page.getByRole("button", { name: "New session" }).click();
  await page.getByRole("dialog").getByRole("button", { name: "Create" }).click();

  const composer = page.getByRole("textbox", { name: "Message XBot" });
  await expect(composer).toBeEnabled();
  await composer.fill("Verify the real Web transport");
  await composer.press("Enter");
  await expect(page.getByText("A real MockLLM response through the XBot HTTP stream.", { exact: true })).toBeVisible({ timeout: 12000 });
  const tool = page.locator('[data-tool="read"]').first();
  await expect(tool).toBeVisible();
  await tool.locator("summary").click();
  await expect(tool.getByText("browser tool result")).toBeVisible();

  await composer.evaluate((element) => {
    const transfer = new DataTransfer();
    const bytes = Uint8Array.from(atob("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="), (character) => character.charCodeAt(0));
    transfer.items.add(new File([bytes], "clipboard.png", { type: "image/png" }));
    element.dispatchEvent(new ClipboardEvent("paste", { bubbles: true, cancelable: true, clipboardData: transfer }));
  });
  await page.getByRole("button", { name: "Send" }).click();
  await expect(page.getByText("The clipboard image reached the real MockLLM.", { exact: true })).toBeVisible();
  const session = await page.evaluate(() => JSON.parse(localStorage.getItem("xbotv2.openSession")!));
  const history = await (await page.request.get(
    `/api/sessions/${session.session_id}/threads/${session.thread_id}/messages`,
  )).json();
  expect(history.items.some((item: { kind: string; media?: unknown[] }) => item.kind === "human_input" && item.media?.length)).toBe(true);

  await page.reload();
  await expect(page.getByText("Verify the real Web transport", { exact: true })).toBeVisible();
  await expect(page.getByText("The clipboard image reached the real MockLLM.", { exact: true })).toBeVisible();
  await expect(page.locator('[data-tool="read"]').first()).toBeVisible();
  await expect(page.locator('img[src*="/artifacts/"]').first()).toBeVisible();
  await expect(composer).toBeEnabled();
  await composer.fill("Continue with a second real turn");
  await composer.press("Enter");
  await expect(page.getByText("The second real turn stayed aligned with the first.", { exact: true })).toBeVisible();

  const settings = page.getByRole("dialog");
  const automatic = settings.getByRole("checkbox", { name: "Automatic" });
  const editCompact = async () => settings.getByRole("button", { name: "compact", exact: true }).click();
  await page.getByRole("button", { name: "Open settings" }).click();
  await editCompact();
  const configured = await automatic.isChecked();
  await automatic.click();
  await settings.getByRole("button", { name: "Workspace", exact: true }).click();
  await settings.getByRole("button", { name: "Global", exact: true }).click();
  await editCompact();
  await expect(automatic).toBeChecked({ checked: !configured });
  await page.keyboard.press("Escape");
  await expect(settings).toBeHidden();
  await page.getByRole("button", { name: "Open settings" }).click();
  await editCompact();
  await expect(automatic).toBeChecked({ checked: !configured });
});
