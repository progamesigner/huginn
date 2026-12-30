# syntax=docker/dockerfile:1

# Images are named in FROM directly so Dependabot can track and bump them.

# base
FROM python:3.15.3-slim-bookworm AS base

# uv
FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

# crates
FROM --platform=$BUILDPLATFORM rust:1.101.0-alpine AS crates

WORKDIR /src

COPY uv.lock ./

# These wheels compile in Rust crates but leave out the license texts of those crates
RUN set -eu -o pipefail; \
    for name in cryptography jiter pydantic_core rpds_py; do \
        url=$(grep -o "https://[^\"]*/$name-[^\"]*\.tar\.gz" uv.lock); \
        mkdir "$name"; \
        wget -qO- "$url" | tar -xz -C "$name" --strip-components=1; \
        cargo vendor --locked --versioned-dirs --manifest-path "$name/Cargo.toml" "vendor/$name"; \
    done; \
    mkdir -p /licenses/crates; \
    cd vendor; \
    find . -type f \( -iname '*LICEN[CS]E*' -o -iname 'COPYING*' -o -iname 'COPYRIGHT*' -o -iname 'NOTICE*' \) ! -name '*.rs' \
        -exec cp --parents {} /licenses/crates/ \;

# builder
FROM base AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_LOCKED=1 \
    UV_NO_DEV=1 \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app

COPY --from=uv /uv /uvx /usr/local/bin/

RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --extra anthropic --extra documents --extra gemini --extra openai --no-install-project

COPY . .

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --extra anthropic --extra documents --extra gemini --extra openai

# CPython's own LICENSE.txt leaves out the libraries it bundles
ADD https://raw.githubusercontent.com/python/cpython/v${PYTHON_VERSION}/Doc/license.rst \
    https://raw.githubusercontent.com/python/cpython/v${PYTHON_VERSION}/Modules/expat/COPYING \
    https://raw.githubusercontent.com/python/cpython/v${PYTHON_VERSION}/Modules/_hacl/Hacl_Streaming_Types.h \
    /licenses/cpython/

RUN set -eu; \
    cp LICENSE /licenses/; \
    cp /usr/local/lib/python*/LICENSE.txt /licenses/cpython/; \
    mkdir /licenses/python; \
    for packages in /usr/local/lib/python*/site-packages /app/.venv/lib/python*/site-packages; do \
        cd "$packages"; \
        find . -type f \( -name '*LICEN[CS]E*' -o -name 'COPYING*' -o -name 'NOTICE*' -o -name 'AUTHORS*' -o -name 'ThirdPartyNotices*' \) \
            -exec cp --parents -t /licenses/python {} +; \
    done

# runtime
FROM base AS runtime

ENV HUGINN_SERVER_HOST=0.0.0.0 \
    PATH=/app/.venv/bin:$PATH

# Playwright's bundled node driver links against libatomic
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 opus-tools \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /licenses/debian \
    && dpkg-query -W -f '/usr/share/doc/${Package}/copyright\n' \
        | xargs cp -rL --parents -t /licenses/debian /usr/share/common-licenses

WORKDIR /app

COPY --chown=nobody:nogroup --from=builder /app /app
COPY --chmod=a+rX --from=builder /licenses /licenses
COPY --chmod=a+rX --from=crates /licenses /licenses

USER nobody:nogroup

RUN python - <<'PYTHON'
import asyncio
from lib.media.encoding import encode_opus
assert asyncio.run(encode_opus(bytes(4800))).startswith(b'OggS')
PYTHON

RUN /app/.venv/lib/python*/site-packages/playwright/driver/node --version

EXPOSE 8000

CMD ["server"]
