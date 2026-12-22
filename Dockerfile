# syntax=docker/dockerfile:1

FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS builder

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

RUN python -m pip install --no-cache-dir "uv==0.12.2"
COPY pyproject.toml uv.lock README.md ./
COPY src/ ./src/
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2 AS runtime

ARG VCS_REF="unknown"
LABEL org.opencontainers.image.source="https://github.com/KamorionLabs/runbook-agent" \
      org.opencontainers.image.revision="$VCS_REF"

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates git openssh-client \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 65532 runbook-agent \
    && useradd --uid 65532 --gid 65532 --create-home --shell /usr/sbin/nologin runbook-agent \
    && install --directory --owner 65532 --group 65532 /work /home/runbook-agent/.ssh

COPY --from=builder --chown=65532:65532 /app/.venv /app/.venv

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/runbook-agent
WORKDIR /work
USER 65532:65532

CMD ["runbook-agent-poll"]
