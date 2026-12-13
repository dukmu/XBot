# XBot releases and upgrades

## Install or upgrade to 0.0.2

Stop the running XBot process before upgrading and start the new executable
with the same data directory. For a new installation, startup creates a
current database. Startup upgrades a 0.0.1 database to storage format 4 before
mounting plugins. A format-2 database runs both release migrations in order.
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

Run the Python suite and the Web unit and browser tests locally. Build the Web
assets into `XBotv2/web_dist`, then run `uv build --no-sources` at the repository
root. Install the wheel in a separate environment and verify its version and
bundled assets. Use `scripts.accept_runtime` to exercise the installed command
and `scripts.verify_upgrade` to upgrade a Git workspace and data directory
created with the previous runtime.

Merge the verified candidate into `main` and tag that commit with the version,
for example `v0.0.2`. Create a GitHub release draft manually and attach the
verified wheel and source distribution. Review the artifacts and release notes
before publishing.
