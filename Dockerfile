# syntax=docker/dockerfile:1

# Images are named in FROM directly so Dependabot can track and bump them.

# base
FROM python:3.15.3-slim-bookworm AS base

# uv
FROM ghcr.io/astral-sh/uv:0.13.14 AS uv

# ffmpeg
FROM mwader/static-ffmpeg:9.1@sha256:dd09509d8c2152bfa601c8c20e3dd166bde906d37951b9f7e8bbd922267f5ac9 AS ffmpeg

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

# runtime
FROM base AS runtime

ENV HUGINN_SERVER_HOST=0.0.0.0 \
    PATH=/app/.venv/bin:$PATH

COPY --from=ffmpeg /ffmpeg /usr/local/bin/ffmpeg
COPY --from=ffmpeg /doc /usr/local/share/doc/ffmpeg
COPY --from=ffmpeg /versions.json /usr/local/share/doc/ffmpeg/versions.json

# Playwright's bundled node driver links against libatomic
RUN apt-get update \
    && apt-get install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY --chown=nobody:nogroup --from=builder /app /app

USER nobody:nogroup

RUN python - <<'PYTHON'
import asyncio
from lib.media.encoding import encode_opus
assert asyncio.run(encode_opus(bytes(4800))).startswith(b'OggS')
PYTHON

RUN /app/.venv/lib/python*/site-packages/playwright/driver/node --version

EXPOSE 8000

CMD ["server"]
