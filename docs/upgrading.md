# Upgrading

Huginn does not keep old spellings working. A config key or HTTP route that a release removes is gone in that release, and this page says what replaces it. Two things make an upgrade safe to rehearse:

- The config loader rejects a removed key with a message that names its replacement, and `huginn config validate` runs the same loader. Validate the config with the new version before deploying it.
- Database changes are Alembic migrations. Apply them with the new version's code before starting it: `alembic upgrade default@head`.

## From v0.25

Run `alembic upgrade default@head` before rolling out the new workers. It adds
`agent_run_attempt.reason`, and v0.25 workers can keep running. A rate limit reported
through a v0.25 worker leaves the column empty. A new worker then reports the turn as
failed and does not try the next entry of the agent's `use` chain. To roll back, stop the new
workers, then run `alembic downgrade 6f7a8b9c0d25` with the new version.

## From v0.24.0

Upgrade to v0.24.0 first if you run anything older. Its [upgrade guide](https://github.com/progamesigner/huginn/blob/v0.24.0/docs/upgrading.md)
covers every earlier version.

Huginn needs PostgreSQL 17 or later. Older servers refuse its connections.

Run `alembic upgrade default@head` before rolling out the new workers. It drops
`message_push.outbox_migration`, which v0.22.0 and older still read. v0.23.0 and
v0.24.0 workers can keep running. Before rolling back to v0.24.0 or earlier, run
`alembic downgrade 5e6f7a8b9c24` with the new version. This restores the empty column
and returns the database to a revision that v0.24.0 recognizes.

Huginn no longer takes over work that v0.19.0 or older left unfinished: messages waiting in
Redis, turns still being answered and queued trigger turns. Let v0.24.0 finish it before
you upgrade.

`huginn config upgrade` is gone. [Convert a v0.13 config](https://github.com/progamesigner/huginn/blob/v0.24.0/docs/upgrading.md#converting-a-v013-config) with
v0.24.0.

Huginn rejects `version: 1`. Set `version: 2`; nothing else in the file has to change.

The top-level `skills` section is gone. Move each of its sources to `assets`, which
v0.24.0 already reads:

| Old setting | New setting |
| --- | --- |
| `skills.source` | `assets.sources.default` |
| `skills.sources.<name>` | `assets.sources.<name>` |
| `glob` in a source | `globs.skill`, with the same value |

If an agent uses `subagents` without setting `subagents.source`, moving `skills.source`
to `default` also makes it a source of subagents. Give it a different name and set
`agents.<name>.skills.source` to that name for each agent that uses it.

A filesystem source without a `glob` read `**/SKILL.md`. Set `globs.skill` to that value to
keep it, because the default in `assets` is `skills/**/SKILL.md`. Keep the other source fields.

An MCP source in `assets` also inherits `inject` and `bind` from its server, which `skills`
did not. If both set the same parameter differently, point the source at a separate
`mcp_servers` entry without that parameter. To keep read access to protected paths,
include the same `read_only_tools` on every source that shares the MCP server.
