# Agent Skills

## Discovery and configuration

The optional skills plugin runs in the current thread, including subagent
threads. It gets the workspace from the thread. The shipped config is shared
with XBot C++.

```yaml
global_dirs:
  - ~/.agents/skills
  - \$${data_dir}/.agents/skills
```

`global_dirs` is an ordered list of additional skill roots. Use an absolute
path, a home-relative path, or a path relative to the current workspace. An
empty list disables these external roots. Workspace skills take precedence.
Within a workspace, discovery scans `.claude/skills`, `.agents/skills`, and
`.opencode/skills`, from the current directory to the nearest Git root, then
the configured global roots. The installed XBot plugin handbook has the
lowest priority. A skill is stored as a directory with a matching `SKILL.md`.

Discovery reads YAML frontmatter. Loading reopens the selected file to read
its current Markdown. The following definition goes in `review/SKILL.md`.

```markdown
---
name: review
description: Review changes for behavioral regressions before a release.
license: Apache-2.0
compatibility: Requires Git in PATH
metadata:
  version: "1.0"
allowed-tools: Read Bash(git status:*)
---

Review $ARGUMENTS. Read [the release checklist](references/release.md) when
checking a release.
```

The frontmatter validates the name, description, and optional standard fields.
List-valued and comma-separated tool declarations are also accepted.
`disable-model-invocation: true` hides a skill from the model tool and blocks
loading it through that tool. `user-invocable: false` disables direct slash
invocation. These two fields are supported invocation extensions.

## Invocation and permissions

The `skill` tool lists names and descriptions with no arguments.
`skill(name="review")` returns the Markdown, source file, and metadata.
The user can send `/review this change` to supply arguments. The plugin
expands `$ARGUMENTS` and numbered placeholders and puts the instructions in the
user message. Supporting files are resolved relative to the skill directory.
The model reads them or runs scripts through the ordinary tools.

`allowed-tools` describes the tools the author expects to use. Only the
permissions plugin's rules authorize calls. The same rules apply to tools used
after loading a skill and to tools used directly. Skill content enters context
once per explicit invocation as a user message or tool result. Its later
retention follows the normal context and compaction rules.

## Integration

The plugin listens to `THREAD_INITIALIZED` for discovery and `ON_TURN_INPUT`
for prompt expansion. It registers the same tool schema throughout the thread.
The commands plugin publishes human-facing prompt entries. Skill activation
does not change the tool schema, the system prefix, or the permission policy.
