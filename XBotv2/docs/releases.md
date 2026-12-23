# XBot releases and upgrades

## Install or upgrade to 0.0.3

Stop the running XBot process before upgrading and start the new executable
with the same data directory. For a new installation, startup creates a
current database. Startup upgrades older databases to storage format 5 before
mounting plugins, applying each pending release in order.

The 0.0.3 migration adds the last interaction time to the session catalog.
It reads one indexed main-thread batch per dated session and leaves Rollout
v2 files intact. A missing or damaged log leaves the date blank and produces
a warning. Sessions with no recorded interaction sort last.

Storage layouts older than format 2 need their original version to export or
upgrade the sessions first.

The 0.0.2 migration moves built-in records to the Peewee storage schema and
rebuilds conversation indexes while converting rollout JSONL to version 2.
Conversation and attachment IDs, object paths, and configuration keys carry
over. The 0.0.1 step moves filesystem policy from `sandbox` to
`permissions.paths` in plugin overlays and agent definitions, then adds the
AgentLoop turn statistics table for development databases that predate it.

Backup directories live under `<data-dir>/migration-backups/`. A database
backup is a standalone SQLite file named `state.sqlite3`. Original
configuration and rollout files that are rewritten are stored under `files/`
using their absolute directory structure. Startup rolls back the database
transaction and restores files it changed if a migration raises an error. If
the process stops abruptly, the database marker keeps the previous version
and the next startup can rebuild from already converted rollouts.

If manual recovery is required, stop XBot first. Move the current database and
any matching WAL and SHM files aside before placing the backup at
`storage/state.sqlite3`. Restore configuration and rollout files to their original paths.
After running the upgraded version, a downgrade requires a consistent backup
of the whole data directory, including rollouts and objects.

## Add a release migration

Add one module named for the target version under `XBotv2/migrations/`.
Declare the preceding storage version and the target version in that module.
Register it in the ordered release list in `runner.py`. The startup runner
reads the current version marker from SQLite and executes only the successive
steps needed to reach the running version. The context exposes the executable
version as `ctx.version`.
The upgrade verification script finds the previous stable tag from Git. A release
without a previous tag can declare its verified source commit in its migration
module. The first release uses a fixed preview commit.

Put every built-in configuration and storage change in that release module.
Keep the target tables, indexes, triggers and domain digests in a versioned
schema snapshot alongside the migration. For example, `v0_0_2.schema.json`
defines format 4. Keep each snapshot fixed when changing plugin models.
The format-4 rollout conversion also uses the AgentLoop event decoder and
projector. Preserve their format-4 behavior when introducing a new event format.
Use the runner's file replacement callback for configuration writes so it can
back up and restore them. The database changes run in the same SQLite
transaction as the marker update. Keep tests for upgrading the previous format,
retaining user data, retrying after failure, and leaving newer versions alone.
Third-party plugins own their migrations.

## Prepare the distribution

Run the Python, XCore, stress, Web unit and browser suites locally.
Use the repository's locked npm dependencies in `XBotv2/web/node_modules`.
The builder exports the committed sources, rebuilds the client, normalizes
the source archive, builds the wheel from that archive and prints SHA-256
hashes. It ignores uncommitted edits. Each output directory must be empty.
For a repeatability check, use the same Python, uv, Node, npm and platform.

```bash
.venv/bin/python -m scripts.build_release ../.cache/release-a
.venv/bin/python -m scripts.build_release ../.cache/release-b
cmp ../.cache/release-{a,b}/*.whl
cmp ../.cache/release-{a,b}/*.tar.gz
```

Install the wheel into a separate virtual environment. Run
`scripts.accept_runtime` and `scripts.accept_scope_shutdown` with its
`--xbot` path. Invoke `python -m scripts.verify_upgrade <empty-directory>`
with that environment's Python from the source checkout. The candidate CLI
is the sibling of that interpreter. Use `--previous-executable` for an
existing verified installation of the preceding release. Run the
[independent plugin example](../.agents/skills/xbot-plugin-development/references/first-plugin.md)
from the installed package. Keep the raw reports outside Git.

Merge the verified candidate into `main` and tag that commit with the version,
for example `v0.0.3`. Create a GitHub release draft manually and attach the
verified wheel and source distribution. Review the artifacts and release notes
before publishing.

## Platform and client acceptance

Once the workflow is on the default branch, manually run **Platform acceptance**
from GitHub Actions for the candidate branch or tag. One Linux job
builds the wheel and all three hosts install that artifact. Check each host's
test count and CLI exit status. See [platform scope](compatibility.md#platform-boundary)
for filesystem and sandbox requirements.

Before a release, ask a user to work in a disposable repository with a
failing test and an unrelated uncommitted change. Use the installed package
and a working model. Record the commit, OS, terminal or browser, task outcome,
where help was needed and whether an interrupted task was recoverable.
Keep sessions and credentials private.

| Client | User task | Evidence to collect |
| --- | --- | --- |
| CLI | Run the repair with `xbot once`, find it with `xbot session list`, and verify the result independently. | The test passes, the unrelated change survives, and exit status and the final report agree with the files. |
| TUI | Resume the task. Type a multiline follow-up, inspect a tool result while output streams, scroll back, steer the task, decline a request, then quit and reopen. | The user can find the controls, read without losing position, tell what is pending and resume without duplicate work. |
| Web | Open the session at desktop and phone widths. Attach a file, reload during streaming, answer a pending question and inspect the result after reconnecting. | Text remains readable, the attachment opens, each answer is applied once and the transcript agrees with the terminal. |

Track human feedback separately from scripted PTY and browser results. Treat
lost edits, unexpected writes, duplicate submissions and a stuck approval as
release blockers. Repeat the affected task after a fix.
