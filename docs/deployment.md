# Deployment

The service ships as a container image at `ghcr.io/progamesigner/huginn`, built from the multi-stage `Dockerfile` at the repository root. The image is multi-arch (`linux/amd64` and `linux/arm64`), so a mixed cluster pulls the right architecture per node from a single manifest.

## What a deployment needs

- PostgreSQL 17 or later, with the migrations applied before the server starts: `alembic upgrade default@head`, run with `HUGINN_DATABASE_URL` set. [Development](development.md#migrations) describes the layout.
- Redis.
- A config file, found through `HUGINN_CONFIG_FILE`, and the environment variables it names. See [Configuration](configuration.md).
- `HUGINN_ENVIRONMENT` set to `staging` or `prod`. The default is `dev`, which must not serve real traffic (see [Logs and the environment setting](#logs-and-the-environment-setting)).
- Run one schema version at a time. Stop every replica before a migration that an [upgrade guide](upgrading.md) marks as breaking.

There is no live reload. A config change takes effect when the process restarts.

## The image

The runtime stage runs as a non-root user and defaults `HUGINN_SERVER_HOST` to `0.0.0.0` so the process binds inside the container. Override the `HUGINN_SERVER_` variables (see [Server settings](configuration.md#server-settings)) through the environment at deploy time. The `huginn` CLI is on `PATH` inside the image. The image includes every provider SDK, the document readers and opus-tools for speech encoding.

Build and run it locally with:

```sh
docker build -t huginn .
docker run --rm -p 8000:8000 huginn
curl http://localhost:8000/healthz
```

Without a config and a database the container still starts and answers `/healthz`; `/readyz` fails until both are reachable.

Inspect the published multi-arch manifest with:

```sh
docker buildx imagetools inspect ghcr.io/progamesigner/huginn:latest
```

### Image tags

A release `vX.Y.Z` publishes these image tags:

| Image tag | Kind | Behavior |
| --- | --- | --- |
| `X.Y.Z` | Immutable | Names this release. |
| `X.Y` | Floating | Follows its patch releases. |
| `X` | Floating | Follows its minor releases. Withheld below `1.0.0`, where a floating `0` would claim compatibility across every minor release the project has yet to make. |
| `latest` | Floating | Follows the most recently promoted stable release. |
| `sha-<short>` | Immutable | Published for each push to `main` after the checks pass. |

Pin an immutable `X.Y.Z` in a deployment and not a floating `X.Y` or `X`, so that a pinned deployment cannot drift underneath itself. A pre-release image gets only its own tag, such as `0.12.0-rc.1`, and leaves `X.Y`, `X` and `latest` where they are.

## Health checks

`/healthz` answers 200 as long as the process is alive. `/readyz` answers 200 when PostgreSQL and Redis both answer a ping. Its body also has an `mcp` field that names any MCP server Huginn cannot reach; an unreachable MCP server does not make the service unready.

```sh
curl http://localhost:8000/healthz
curl http://localhost:8000/readyz
```

## Config and secrets on Kubernetes

One arrangement that keeps the real config out of the image and out of the source repository:

1. A kustomize `configMapGenerator` turns the config file into a Kubernetes `ConfigMap`, which is mounted at `/etc/huginn/config.yaml` inside the pod.
2. The same `ConfigMap` sets `HUGINN_CONFIG_FILE=/etc/huginn/config.yaml`, which is how the server finds that file instead of the default `huginn.yaml`.
3. Secrets stay out of the config file. A kustomize `secretGenerator` builds a Kubernetes `Secret` from an env file that is not committed, plus the database and Redis URLs, and the pod receives them as environment variables. The config refers to them through `${VAR}` interpolation or `value_from`.

A config change is applied by redeploying the manifests. The generated `ConfigMap` gets a new name when its content changes, so applying it rolls the pod and the new process reads the new file. Pin the image through kustomize `newTag`, so that publishing a release does not deploy it and a rollout is a separate, deliberate change.

## Logs and the environment setting

Logs are JSON lines on stderr. `HUGINN_ENVIRONMENT=dev` switches to colored console lines and drops the root level to DEBUG, where vendor SDKs log their full request bodies, including prompts and conversation history. It is a data boundary, not a formatting switch, so `HUGINN_ENVIRONMENT` must never be `dev` anywhere real traffic lands. [Architecture](architecture.md#logging) lists what the code keeps out of the logs.

## Housekeeping commands

- `huginn blobs prune` deletes expired stored files that nothing references. `--dry-run` only counts them.
- `huginn audit redis` counts the keys in the Redis database by kind and lists the ones it cannot classify.
- `huginn router dataset`, `eval` and `shadow` export routing decisions and compare router engines.

Run each with `--help` for its options.

## Publishing a release

This section is for whoever maintains the repository or a fork of it.

### Image builds in CI

- The `docker` check builds the image on main pushes, pull requests and merge groups, then runs its entrypoints without pushing. It builds for the runner's architecture; main publishes build both supported architectures.
- After checks pass, each push to `main` publishes only `sha-<short>`. Pull requests never publish.

### Releasing

A release is a signed tag on `main`. Pushing the tag is the whole procedure, and there is nothing to click afterwards. `pyproject.toml` holds the version of record. CI refuses to publish a tag that disagrees with it or that points off `main`, so the bump and the tag travel together. Wait for the main publish workflow to succeed for that exact commit before pushing its tag. Tag CI checks the version and successful main publish, verifies the image's OCI revision, and promotes the existing image digest without rebuilding or repeating the full checks. It makes the GitHub release public after promotion succeeds:

```sh
# set version = "X.Y.Z" in pyproject.toml and commit it, then
git tag -s vX.Y.Z -m 'Release vX.Y.Z'
git push origin vX.Y.Z
```

Tag naming rules:

- The leading `v` is stripped, so `v1.2.3` publishes `1.2.3` and not `v1.2.3`. Every stable release updates its applicable floating tags, including older versions released later.
- `vX.Y.Z` and the pre-releases `vX.Y.Z-alpha.N`, `vX.Y.Z-beta.N` and `vX.Y.Z-rc.N` are the only accepted spellings. A tag CI cannot read that way fails and does not publish. Build metadata (`+...`) is not accepted.
- A pre-release tag matches `pyproject.toml` however PEP 440 spells the same version, so `v0.12.0-rc.1` matches `0.12.0rc1` and `0.12.0-rc.1` alike. Other labels are refused because PEP 440 has no spelling for them.
- A pre-release is marked as one on GitHub and never becomes the latest release.
