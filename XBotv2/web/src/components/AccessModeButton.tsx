/* Preset model ported from DeepSeek Harness ui-permission-presets (MIT): the
 * host supplies kebab-case presets, the UI title-cases them, and Full access
 * sits behind an explicit confirmation. */
import { ShieldCheck, TriangleAlert, X } from "lucide-react";
import { useState } from "react";
import type { JsonObject } from "../api/types";

export type AccessPreset = "readonly" | "workspace-write" | "danger-full-access";

const FULL_ACCESS_PRESET: AccessPreset = "danger-full-access";

export const ACCESS_PRESETS: AccessPreset[] = [
  "readonly",
  "workspace-write",
  "danger-full-access",
];

/** ``danger-full-access`` has a product label of its own. */
export function displayAccessPreset(preset: AccessPreset): string {
  return preset === FULL_ACCESS_PRESET
    ? "Full access"
    : preset.split("-").map((word) => word.charAt(0).toUpperCase() + word.slice(1)).join(" ");
}

/** Confirmation for changes to the Sandbox policy. */
export const FULL_ACCESS_CONFIRM = {
  title: "Enable Full access?",
  description:
    "Full access lets tools write outside the workspace and use the network. "
    + "Tool approvals still follow the session's permission settings.",
  enable: "Enable Full access",
  /** Ported acknowledgement gate: the primary action waits for this. */
  acknowledge: "I understand the risks and want to continue",
  cancel: "Cancel",
  close: "Close",
};


export function patchForPreset(preset: AccessPreset): JsonObject {
  switch (preset) {
    case "danger-full-access":
      return { enabled: true, workspace_write: "allow", external_write: "allow", network: true };
    case "workspace-write":
      return { enabled: true, workspace_write: "allow", external_write: "deny", network: true };
    default:
      return { enabled: true, workspace_write: "readonly", external_write: "deny", network: false };
  }
}

export function AccessModeButton({
  mode,
  disabled,
  onSelect,
}: {
  mode: string | undefined;
  disabled?: boolean;
  onSelect: (preset: AccessPreset) => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [acknowledged, setAcknowledged] = useState(false);
  const current = ACCESS_PRESETS.find((preset) => preset === mode);
  const label = current ? displayAccessPreset(current)
    : mode === "off" ? "Sandbox off"
    : mode === "custom" ? "Custom" : "Unavailable";

  const choose = async (preset: AccessPreset) => {
    if (preset === FULL_ACCESS_PRESET && current !== FULL_ACCESS_PRESET) {
      // The ported gate is a dialog of its own, so the menu closes under it.
      setOpen(false);
      setAcknowledged(false);
      setConfirming(true);
      return;
    }
    setOpen(false);
    await onSelect(preset);
  };

  return (
    <div className="access-mode">
      <button
        type="button"
        className="composer-tool access-mode-button"
        aria-label={`Access mode, current: ${label}`}
        title={`Access mode, current: ${label}`}
        disabled={disabled || label === "Unavailable"}
        onClick={() => {
          setConfirming(false);
          setOpen((value) => !value);
        }}
      >
        <ShieldCheck size={14} />
        <span className="access-mode-label">{label}</span>
      </button>
      {open && (
        <div className="access-mode-menu" role="menu" aria-label="Access mode">
          {ACCESS_PRESETS.map((preset) => (
            <button
              key={preset}
              type="button"
              role="menuitemradio"
              aria-checked={preset === current}
              className={`access-mode-option${preset === current ? " is-current" : ""}`}
              data-preset={preset}
              onClick={() => void choose(preset)}
            >
              {displayAccessPreset(preset)}
            </button>
          ))}
        </div>
      )}
      {confirming && (
        // Ported risk confirmation: a dialog whose primary action stays
        // unavailable until the acknowledgement is checked.
        <div className="dialog-backdrop" role="presentation" onMouseDown={(event) => {
          if (event.currentTarget === event.target) setConfirming(false);
        }}>
          <section
            className="dialog access-confirm-dialog"
            role="dialog"
            aria-modal="true"
            aria-labelledby="access-confirm-title"
            onKeyDown={(event) => {
              if (event.key === "Escape") setConfirming(false);
            }}
          >
            <header className="access-confirm-head">
              <h2 id="access-confirm-title">{FULL_ACCESS_CONFIRM.title}</h2>
              <button
                type="button"
                className="icon-button"
                aria-label={FULL_ACCESS_CONFIRM.close}
                title={FULL_ACCESS_CONFIRM.close}
                onClick={() => setConfirming(false)}
              >
                <X size={15} />
              </button>
            </header>
            <div className="access-confirm-warning">
              <TriangleAlert size={18} aria-hidden />
              <p>{FULL_ACCESS_CONFIRM.description}</p>
            </div>
            <label className="access-confirm-acknowledge">
              <input
                type="checkbox"
                autoFocus
                checked={acknowledged}
                onChange={(event) => setAcknowledged(event.currentTarget.checked)}
              />
              <span>{FULL_ACCESS_CONFIRM.acknowledge}</span>
            </label>
            <div className="access-confirm-actions">
              <button type="button" className="secondary-button" onClick={() => setConfirming(false)}>
                {FULL_ACCESS_CONFIRM.cancel}
              </button>
              <button
                type="button"
                className="primary-button"
                disabled={!acknowledged}
                onClick={() => {
                  setConfirming(false);
                  setAcknowledged(false);
                  void onSelect(FULL_ACCESS_PRESET);
                }}
              >
                {FULL_ACCESS_CONFIRM.enable}
              </button>
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
