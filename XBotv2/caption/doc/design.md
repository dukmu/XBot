# Caption

Caption assigns a title from the first non-empty human message while the title is provisional. This runs locally by default. `model_caption: true` enables an auxiliary model request and records its usage. If that request returns empty text, the caption uses the same local preview. Provider failures allow a later turn to retry. Subagent threads keep the title assigned by their parent.

The default enables `auto` and `allow_access`, uses a 60-character title, and reserves 96 output tokens when model captions are enabled. Set `auto: false` to keep only manual captioning. The `caption` tool accepts `action: "get"` or `"set"` when access is enabled on the main Agent. Retry bookkeeping is runtime-local.
