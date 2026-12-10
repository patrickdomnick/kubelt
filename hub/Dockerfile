# kublet-hub, one codebase, two images. Build context: this folder (hub/).
#
#   docker build --target home  -t kublet-hub:latest   .   # LAN hub: sources, /img, publisher, /admin
#   docker build --target frame -t kublet-frame:latest .   # sealed internet-facing frame (no secrets)
#
# uv only lives in the build stages; the final images carry just a ready venv.

# Chainguard Python, pinned by digest. To update: docker pull both tags, then
#   docker image inspect --format '{{index .RepoDigests 0}}' cgr.dev/chainguard/python:latest
# Keep the two in step (same Python version: the venv links to /usr/bin/python3.x).
ARG FRAME_BUILD_IMAGE=cgr.dev/chainguard/python:latest-dev@sha256:d3a936559d7eb2e065acf7922094f2e256655cd72876527ed9603ee7398f3626
ARG FRAME_RUN_IMAGE=cgr.dev/chainguard/python:latest@sha256:f6d8571ccb3fb485211881399211d4d510cfc885d63950fc1400bc7d1b905685

# ---- home: the LAN hub (keeps the API keys) --------------------------------------------------
FROM python:3.13-slim AS home-build
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
# dependencies first (cached layer), then the package itself (installed, not editable)
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --extra home --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --extra home --no-editable

FROM python:3.13-slim AS home
# DejaVu Sans Bold for message banners and cards
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/*
COPY --from=home-build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    KUBLET_MODE=home \
    KUBLET_HUB_CONFIG=/config/config.yml \
    KUBLET_HUB_DATA=/data
VOLUME /data
EXPOSE 8199
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8199/healthz', timeout=4)"]
CMD ["kublet-hub"]

# ---- frame: sealed, internet-facing, base package only (aiohttp), no shell -------------------
FROM ${FRAME_BUILD_IMAGE} AS frame-build
USER root
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/bin/python \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable \
 && /opt/venv/bin/python -c "import kublet_hub.frame" \
 && ! /opt/venv/bin/python -c "import PIL" 2>/dev/null

FROM ${FRAME_RUN_IMAGE} AS frame
COPY --from=frame-build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    KUBLET_MODE=frame \
    KUBLET_FEED_DIR=/feed \
    KUBLET_STATE_DIR=/state \
    KUBLET_PORT=8200
USER 65532:65532
EXPOSE 8200
HEALTHCHECK --interval=60s --timeout=5s --start-period=10s \
    CMD ["/opt/venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8200/healthz', timeout=4)"]
ENTRYPOINT ["/opt/venv/bin/python", "-m", "kublet_hub"]
