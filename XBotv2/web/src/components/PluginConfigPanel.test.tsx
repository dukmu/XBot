import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { describe, expect, it, vi } from "vitest";
import { XBotApiError } from "../api/client";
import type { PluginConfigCatalog } from "../api/types";
import { PluginConfigPanel, type PluginConfigEdits, type PluginConfigPanelProps } from "./PluginConfigPanel";

const catalog: PluginConfigCatalog = {
  scope: "global",
  workspace_root: "/workspace",
  revision: "abcdef1234567890",
  applies_to: "new_sessions",
  plugins: [
    {
      plugin_id: "compact",
      name: "compact",
      editable: true,
      config_schema: {
        type: "object",
        properties: {
          automatic: { default: true, title: "Automatic", type: "boolean" },
          trigger_ratio: { default: 0.8, title: "Trigger Ratio", type: "number" },
        },
      },
      scope_config: { automatic: true },
      effective_config: { automatic: true },
      unavailable_reason: "",
    },
    {
      plugin_id: "sandbox",
      name: "sandbox",
      editable: true,
      config_schema: {
        type: "object",
        properties: { path: { title: "Path", type: "string" } },
        required: ["path"],
      },
      scope_config: {},
      effective_config: {},
      unavailable_reason: "",
    },
    {
      plugin_id: "skills",
      name: "skills",
      editable: false,
      config_schema: null,
      scope_config: {},
      effective_config: {},
      unavailable_reason: "This plugin does not declare a Pydantic Config model.",
    },
  ],
};

function renderPanel(props: Partial<PluginConfigPanelProps> = {}) {
  const load = vi.fn().mockResolvedValue(catalog);
  const update = vi.fn().mockImplementation(
    (_sessionId: string, _threadId: string, pluginId: string, _scope: string, _revision: string, config: Record<string, unknown>) =>
      Promise.resolve({
        ...catalog,
        revision: "second-revision",
        plugins: catalog.plugins.map((plugin) => (
          plugin.plugin_id === pluginId
            ? { ...plugin, scope_config: config, effective_config: config }
            : plugin
        )),
      }),
  );
  function Panel() {
    const [edits, setEdits] = useState<PluginConfigEdits>({});
    return <PluginConfigPanel sessionId="s1" threadId="t1" scope="global" load={load} update={update}
      edits={edits} setEdits={setEdits} {...props} />;
  }
  render(<Panel />);
  return { load, update };
}

const pluginList = () => screen.getByRole("navigation", { name: "Plugin configurations" });
const listedPlugins = () => within(pluginList()).getAllByRole("button").map((button) => button.textContent);

describe("PluginConfigPanel", () => {
  it("offers the declared plugins and folds away the rest", async () => {
    renderPanel();

    await screen.findByRole("button", { name: "compact" });
    expect(listedPlugins()).toEqual(["compact", "sandbox"]);
    fireEvent.click(screen.getByText("1 plugin declares no configuration"));
    fireEvent.click(screen.getByRole("button", { name: "skills" }));
    expect(screen.getByText("This plugin does not declare a Pydantic Config model.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Save plugin configuration" })).toBeNull();
  });

  it("keeps each plugin's draft when editing and discarding another plugin", async () => {
    renderPanel();
    await screen.findByRole("button", { name: "compact" });
    fireEvent.click(screen.getByLabelText("Automatic"));
    fireEvent.click(screen.getByRole("button", { name: "sandbox" }));
    fireEvent.change(screen.getByLabelText("Path"), { target: { value: "/tmp/draft" } });

    fireEvent.click(screen.getByRole("button", { name: "compact" }));
    expect(screen.getByLabelText("Automatic")).not.toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    fireEvent.click(screen.getByRole("button", { name: "sandbox" }));
    expect(screen.getByLabelText("Path")).toHaveValue("/tmp/draft");
  });

  it("saves only a changed layer and can discard the change", async () => {
    const { update } = renderPanel();
    await screen.findByRole("button", { name: "compact" });

    const save = screen.getByRole("button", { name: "Save plugin configuration" });
    expect(save).toBeDisabled();
    expect(screen.queryByRole("button", { name: "Discard" })).toBeNull();

    fireEvent.click(screen.getByLabelText("Automatic"));
    expect(save).toBeEnabled();
    expect(screen.getByText("Unsaved changes")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Discard" }));
    expect(screen.getByRole("button", { name: "Save plugin configuration" })).toBeDisabled();

    fireEvent.click(screen.getByLabelText("Automatic"));
    fireEvent.click(screen.getByRole("button", { name: "Save plugin configuration" }));
    await waitFor(() => expect(update).toHaveBeenCalledWith(
      "s1", "t1", "compact", "global", "abcdef1234567890", { automatic: false },
    ));
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save plugin configuration" })).toBeDisabled();
  });

  it("blocks saving while a required field is empty", async () => {
    renderPanel();
    fireEvent.click(await screen.findByRole("button", { name: "sandbox" }));

    fireEvent.change(screen.getByLabelText("Path"), { target: { value: "/tmp" } });
    expect(screen.getByRole("button", { name: "Save plugin configuration" })).toBeEnabled();

    fireEvent.change(screen.getByLabelText("Path"), { target: { value: "" } });
    expect(screen.getByText("Path is required.")).toBeVisible();
    expect(screen.getByText("1 field needs attention")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save plugin configuration" })).toBeDisabled();
  });

  it("shows a save failure and keeps the draft available to retry", async () => {
    const { update } = renderPanel();
    update.mockRejectedValueOnce(new Error("Configuration update unavailable"));
    await screen.findByRole("button", { name: "compact" });

    const automatic = screen.getByLabelText("Automatic");
    const save = screen.getByRole("button", { name: "Save plugin configuration" });
    fireEvent.click(automatic);
    fireEvent.click(save);

    expect(await screen.findByRole("alert")).toHaveTextContent("Configuration update unavailable");
    expect(automatic).not.toBeChecked();
    expect(save).toBeEnabled();

    fireEvent.click(save);
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("retries applying a configuration already written using its saved revision", async () => {
    const { update } = renderPanel({ scope: "session" });
    update.mockRejectedValueOnce(new XBotApiError(
      503, "configuration_refresh_failed",
      "Configuration was saved. Retry to refresh active threads.", true,
      { revision: "written-revision" },
    ));
    await screen.findByRole("button", { name: "compact" });
    fireEvent.click(screen.getByLabelText("Automatic"));
    fireEvent.click(screen.getByRole("button", { name: "Save plugin configuration" }));

    expect(await screen.findByText("Saved to disk")).toBeVisible();
    expect(screen.getByRole("alert")).toHaveTextContent("Retry to refresh active threads");
    fireEvent.click(screen.getByRole("button", { name: "Retry refresh" }));
    expect(await screen.findByText("Saved")).toBeVisible();
    expect(update).toHaveBeenLastCalledWith(
      "s1", "t1", "compact", "session", "written-revision", { automatic: false },
    );
  });

  it("keeps the form usable when the advanced JSON is invalid", async () => {
    renderPanel();
    await screen.findByRole("button", { name: "compact" });

    fireEvent.click(screen.getByText("Advanced JSON"));
    const editor = screen.getByLabelText("Plugin configuration JSON");
    fireEvent.change(editor, { target: { value: "{ broken" } });
    expect(screen.getByRole("alert")).toBeVisible();
    expect(screen.getByText("Unsaved changes")).toBeVisible();
    expect(screen.getByRole("button", { name: "Save plugin configuration" })).toBeDisabled();
    expect(screen.getByLabelText("Automatic")).toBeChecked();

    fireEvent.change(editor, { target: { value: '{"automatic": false}' } });
    expect(screen.getByLabelText("Automatic")).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Save plugin configuration" })).toBeEnabled();
  });

  it("reports a catalog failure instead of an empty editor", async () => {
    renderPanel({ load: vi.fn().mockRejectedValue(new Error("catalog unavailable")) });

    expect(await screen.findByText("catalog unavailable")).toBeVisible();
    expect(screen.queryByRole("navigation", { name: "Plugin configurations" })).toBeNull();
  });
});
