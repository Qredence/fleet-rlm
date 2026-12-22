FROM docker.io/library/python:3.13-slim@sha256:7249d5587b78209a006dc4a3b5340678f84ea729239193aa559962cd8c1fce50

COPY --from=ghcr.io/astral-sh/uv:0.12.21@sha256:a7aed3216253ee804de3e2d8afa5073baa1a177335345d43845cd4165e43b711 /uv /uvx /usr/local/bin/
RUN apt-get update \
    && apt-get install -y --no-install-recommends libreoffice-calc libreoffice-impress libreoffice-writer fonts-liberation poppler-utils tesseract-ocr-eng tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

COPY backend/snapshot/requirements.lock /tmp/requirements.lock
RUN uv pip sync --system --no-cache --only-binary :all: --require-hashes /tmp/requirements.lock \
    && rm /tmp/requirements.lock

# Sandboxes install packages with uv only.
ENV UV_SYSTEM_PYTHON=1
RUN uv pip uninstall --system pip \
    && rm -f /usr/local/bin/pip /usr/local/bin/pip3 /usr/local/bin/pip3.13 \
    && printf '#!/bin/sh\necho "pip is disabled in Fleet sandboxes; use: uv pip install <package>" >&2\nexit 1\n' \
        > /usr/local/bin/pip \
    && chmod 755 /usr/local/bin/pip \
    && ln -s pip /usr/local/bin/pip3 \
    && ln -s pip /usr/local/bin/pip3.13

COPY backend/skills/ /opt/skills/
RUN rm -f /opt/skills/*/scripts/host_tools.py \
    && chmod -R a-w /opt/skills \
    && mkdir -p /workspace/files /workspace/artifacts
WORKDIR /workspace
