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
The shared CI scenario finds the previous stable tag from Git. A release
without a previous tag can declare its verified source commit in its migration
module. The first release uses a fixed preview commit.

Put every built-in configuration and storage change in that release module.
Use the runner's file replacement callback for configuration writes so it can
back up and restore them. The database changes run in the same SQLite
transaction as the marker update. Keep tests for upgrading the previous format,
retaining user data, retrying after failure, and leaving newer versions alone.
Third-party plugins own their migrations.

## Prepare the distribution

Push the release candidate and wait for the Verify XBot workflow. It runs the
Python suite on 3.11 and 3.13 with Chromium and a real terminal, runs the Web
unit and browser tests, and builds and verifies the installed wheel. The wheel
check creates a Git workspace and data directory with the previous runtime,
then upgrades, replays model requests, resumes and reopens that fixture with
the candidate.

Merge the verified candidate into `main` and tag that commit with the version,
for example `v0.0.2`. The tag workflow repeats verification and creates a
GitHub release draft with the wheel and source distribution. Review the
artifacts and notes before publishing the draft.
