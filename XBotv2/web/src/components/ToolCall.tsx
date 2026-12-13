/* Presentation adapted from DeepSeek Harness ui-tool (MIT). */
import { Check, ChevronRight, Circle, CircleDot, LoaderCircle, ScanSearch, Sparkles, X } from "lucide-react";
import { memo, useState } from "react";
import type { TodoItemData } from "../api/types";
import type { ToolEntry } from "../state/runtime";
import { DiffBlock, type DiffHunk } from "./DiffBlock";
import { ToolArtifacts } from "./ToolArtifacts";
import { SearchCard, searchCard } from "./SearchCard";
import { ToolOutput } from "./ToolOutput";

/** Row title dsh gives a to-do update, whatever the tool is called. */
const TODO_ROW_TITLE = "Update to-do list";
/** Ported skill row: `Skill <name>` with an instructions disclosure. */
const SKILL_ROW_TITLE = "Skill";
const SKILL_INSTRUCTIONS = "Instructions";

export const ToolCall = memo(function ToolCall({
  tool,
  selected = false,
  onSelect,
  skill = false,
}: {
  tool: ToolEntry;
  selected?: boolean;
  onSelect?: (tool: ToolEntry) => void;
  /** The catalog registers this tool under the skills namespace. */
  skill?: boolean;
}) {
  const running = tool.status === "running" || tool.status === "pending";
  const todos = todoItems(tool);
  // The ported skill row opens on arrival: loaded instructions are the point of
  // the call.
  const [open, setOpen] = useState(skill);
  return (
    <details
      className={`tool-block status-${tool.status}${selected ? " tool-block-selected" : ""}`}
      data-state={running ? "running" : tool.status}
      data-tool={tool.name}
      open={open}
      onToggle={(event) => setOpen(event.currentTarget.open)}
    >
      <summary data-testid={`tool-row-${tool.toolCallId}`}>
        <span className="tool-status-icon">
          {running
            ? <LoaderCircle size={14} className="spin" />
            : skill
              ? <Sparkles size={14} />
              : tool.status === "success" || tool.status === "approved" ? <Check size={14} /> : <X size={14} />}
        </span>
        <span className="tool-name">{todos ? TODO_ROW_TITLE : skill ? SKILL_ROW_TITLE : tool.name}</span>
        <i className="tool-separator" aria-hidden />
        <span className="tool-summary">{skill ? tool.name : toolSummary(tool, todos)}</span>
        <ChevronRight size={13} className="summary-chevron" />
      </summary>
      {open && (
        <div className={`tool-details${skill ? " skill-details" : ""}`}>
          {skill ? <SkillBody tool={tool} /> : <ToolBody tool={tool} todos={todos} />}
          <ToolMedia tool={tool} />
          {onSelect && (
            <button type="button" className="tool-inspect" onClick={() => onSelect(tool)}>
              <ScanSearch size={12} /> Inspect
            </button>
          )}
        </div>
      )}
    </details>
  );
});

function SkillBody({ tool }: { tool: ToolEntry }) {
  const instructions = typeof tool.result === "string"
    ? tool.result
    : tool.result === null || tool.result === ""
      ? tool.status === "running" || tool.status === "pending" ? "Loading the skill…" : "No instructions"
      : JSON.stringify(tool.result, null, 2);
  return (
    <>
      <section className="skill-instructions" aria-label={SKILL_INSTRUCTIONS}>
        <div className="skill-instructions-title">{SKILL_INSTRUCTIONS}</div>
        <pre className="skill-instructions-body">{instructions}</pre>
      </section>
      {tool.error && <Detail label="Error" value={tool.error} />}
    </>
  );
}

function ToolBody({ tool, todos }: { tool: ToolEntry; todos: TodoItemData[] | null }) {
  const args = recordOf(tool.args);
  const command = stringOf(args.command);
  const path = stringOf(args.path);
  const query = stringOf(args.query);
  const terminalTool = Boolean(command && /(?:shell|bash|exec|terminal|command)/i.test(tool.name));
  const argumentsBlock = <ToolArguments value={tool.args} omit={terminalTool ? "command" : undefined} />;
  if (todos) return <>{argumentsBlock}<TodoChecklist items={todos} /></>;
  // A search keeps its structured result until now: the ported card groups the
  // matches per file instead of dumping the tool's JSON into the row.
  const search = searchCard(tool);
  if (search) return <>{argumentsBlock}<SearchCard {...search} /></>;
  const diff = appliedDiff(tool);
  if (diff) return <><DiffBlock diffs={[diff]} maxLines={8} />{argumentsBlock}</>;
  if (terminalTool) {
    return (
      <>
        <section className="tool-specialized-card tool-terminal-result">
          <div className="tool-detail-section tool-command-argument">
            <ToolOutput label="Command" value={command} />
          </div>
          {resultDetails(tool, "Output")}
        </section>
        {argumentsBlock}
      </>
    );
  }
  if (path && /(?:file|read|write|edit|patch)/i.test(tool.name)) {
    return (
      <>{argumentsBlock}{resultBlock(tool, "tool-file-result")}</>
    );
  }
  if (query && /search/i.test(tool.name)) {
    return (
      <>{argumentsBlock}{resultBlock(tool, "tool-search-result")}</>
    );
  }
  return (
    <>
      {argumentsBlock}
      {tool.result !== null && tool.result !== "" && <Detail label="Result" value={tool.result} />}
      {tool.data !== null && <Detail label="Data" value={tool.data} />}
      {tool.error && <Detail label="Error" value={tool.error} />}
    </>
  );
}

function ToolMedia({ tool }: { tool: ToolEntry }) {
  return <>
    {tool.images.filter((media) => typeof media.url === "string" && String(media.media_type).startsWith("image/")).map((media) => (
      <a key={String(media.id)} href={String(media.url)} target="_blank" rel="noreferrer"><img src={String(media.url)} alt={String(media.name || media.media_type)} /></a>
    ))}
    <ToolArtifacts artifacts={[...tool.artifacts, ...tool.images.filter((media) => !String(media.media_type).startsWith("image/"))]} />
  </>;
}

function appliedDiff(tool: ToolEntry): DiffHunk | null {
  if (tool.name !== "edit" || tool.status !== "success") return null;
  const data = recordOf(tool.data);
  if (data.changed !== true) return null;
  const args = recordOf(tool.args);
  const path = stringOf(args.path);
  if (!path.trim()) return null;
  if (args.mode === "patch" && typeof args.patch === "string") {
    return { path, patch: args.patch };
  }
  if (args.mode === "write" && typeof args.content === "string") {
    return { path, oldText: null, newText: args.content };
  }
  if (
    args.mode === "replace"
    && typeof args.old_text === "string"
    && typeof args.new_text === "string"
  ) {
    return { path, oldText: args.old_text, newText: args.new_text };
  }
  return null;
}

function Detail({ label, value }: { label: string; value: unknown }) {
  return <div className="tool-detail-section"><ToolOutput label={label} value={value} /></div>;
}

function resultBlock(tool: ToolEntry, className: string) {
  return <section className={`tool-specialized-card ${className}`}>{resultDetails(tool, "Result")}</section>;
}

function resultDetails(tool: ToolEntry, label: string) {
  const hasResult = tool.result !== null && tool.result !== "";
  const hasError = tool.error !== null;
  const placeholder = tool.status === "running" || tool.status === "pending"
    ? "Waiting for output…"
    : "No output";
  return (
    <>
      <Detail label={label} value={hasResult ? tool.result : placeholder} />
      {hasError && <Detail label="Error" value={tool.error} />}
    </>
  );
}

function ToolArguments({ value, omit }: { value: unknown; omit?: string }) {
  const entries = Object.entries(recordOf(value)).filter(([name, value]) => name !== omit && value !== null);
  if (omit && entries.length === 0) return null;
  return (
    <details className="tool-arguments" aria-label="Arguments">
      <summary>
        <span>Arguments</span>
        <span className="tool-arguments-count">{entries.length} {entries.length === 1 ? "parameter" : "parameters"}</span>
      </summary>
      <div className="tool-arguments-body">
        {entries.length === 0
          ? <span className="tool-arguments-empty">No arguments</span>
          : entries.map(([name, argument]) => (
            <div className="tool-argument-card" key={name}>
              <ToolOutput label={name} value={argument} />
            </div>
          ))}
      </div>
    </details>
  );
}

function toolSummary(tool: ToolEntry, todos: TodoItemData[] | null): string {
  if (tool.status === "denied") return "denied";
  if (tool.status === "approved") return "approved";
  if (tool.status === "error") return "failed";
  if (todos) {
    const completed = todos.filter((item) => item.status === "completed").length;
    const activeItems = todos.filter((item) => item.status === "in_progress");
    const active = activeItems[0];
    // The summary names one active item; the rest are counted, exactly as the
    // ported row does ("+1" when a second item is in progress).
    const rest = Math.max(0, activeItems.length - 1);
    const suffix = rest > 0 ? ` +${rest}` : "";
    return active
      ? `${completed}/${todos.length} completed · ${active.activeForm || active.subject}${suffix}`
      : `${completed}/${todos.length} completed${suffix}`;
  }
  const args = recordOf(tool.args);
  return stringOf(args.path) || stringOf(args.command) || stringOf(args.query) || stringOf(args.subject) || stringOf(args.objective) || tool.status;
}

function todoItems(tool: ToolEntry): TodoItemData[] | null {
  const projection = recordOf(tool.data);
  if (projection.kind !== "todo_snapshot") return null;
  const raw = projection.tasks;
  if (!Array.isArray(raw)) return null;
  const items: TodoItemData[] = [];
  for (const value of raw) {
    const item = recordOf(value);
    if (typeof item.subject !== "string" || !["pending", "in_progress", "completed"].includes(String(item.status))) return null;
    const activeForm = stringOf(item.activeForm);
    const owner = stringOf(item.owner);
    items.push({
      id: stringOf(item.id),
      subject: item.subject,
      status: item.status as TodoItemData["status"],
      blocks: arrayOfStrings(item.blocks),
      blockedBy: arrayOfStrings(item.blockedBy),
      ...(activeForm ? { activeForm } : {}),
      ...(owner ? { owner } : {}),
    });
  }
  return items;
}

function arrayOfStrings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((entry): entry is string => typeof entry === "string") : [];
}

function todoTally(items: TodoItemData[]): string {
  const counts: [TodoItemData["status"], string][] = [
    ["completed", "completed"],
    ["in_progress", "in progress"],
    ["pending", "pending"],
  ];
  return counts
    .map(([status, label]) => [items.filter((item) => item.status === status).length, label] as const)
    .filter(([count]) => count > 0)
    .map(([count, label]) => `${count} ${label}`)
    .join(" · ");
}

function TodoChecklist({ items }: { items: TodoItemData[] }) {
  return (
    <section className="todo-checklist" aria-label="Task list">
      {items.length > 0 && (
        <span className="todo-tally" data-testid="todo-tally">{todoTally(items)}</span>
      )}
      {items.length === 0 && <div className="todo-empty">No tasks</div>}
      {items.map((item) => (
        <div
          className={`todo-item todo-${item.status}`}
          key={item.id || item.subject}
          title={item.id ? `#${item.id}` : undefined}
        >
          {item.status === "completed" ? <Check size={14} /> : item.status === "in_progress" ? <CircleDot size={14} /> : <Circle size={14} />}
          {/* dsh's item line is "<status> <subject>". */}
          <span className="todo-item-text">{item.status} {item.subject}</span>
          {item.status === "in_progress" && item.activeForm && (
            <small>{item.activeForm}</small>
          )}
        </div>
      ))}
    </section>
  );
}

function recordOf(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function stringOf(value: unknown): string {
  return typeof value === "string" ? value : "";
}
