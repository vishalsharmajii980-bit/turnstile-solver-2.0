FROM python:3.13-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONWARNINGS=ignore \
    MAX_WORKERS=2 \
    PORT=9988 \
    HEADLESS=false \
    XDG_CACHE_HOME=/opt/browser-cache \
    TMPDIR=/opt/browser-tmp \
    BROWSER_MANIFEST=/opt/browser-cache/browser-manifest.json

# System deps for headed Camoufox/Firefox under Xvfb. Real CF widgets
# refuse to render on --headless=new builds (HeadlessChrome UA, missing
# GPU/audio signals); running headed under Xvfb keeps the fingerprint
# clean. Camoufox bundles its own Firefox via `python -m camoufox fetch`.
RUN apt-get update && apt-get install -y --no-install-recommends \
        xvfb \
        xauth \
        x11-utils \
        xdotool \
        scrot \
        dbus \
        procps \
        dumb-init \
        ca-certificates \
        fonts-liberation \
        fonts-noto-core \
        fonts-noto-cjk \
        fonts-dejavu-core \
        libgtk-3-0 \
        libdbus-glib-1-2 \
        libxt6 \
        libxtst6 \
        libx11-6 \
        libasound2 \
        libx11-xcb1 \
        libxcomposite1 \
        libxdamage1 \
        libxfixes3 \
        libxrandr2 \
        libpango-1.0-0 \
        libnss3 \
        libatk1.0-0 \
        libatk-bridge2.0-0 \
        libcups2 \
        libxkbcommon0 \
        libgbm1 \
        libglib2.0-0 \
        libexpat1 \
        libxshmfence1 \
        libdrm2 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Pin the asset as well as the Python wrapper; latest releases may rename binaries.
# This content-qualified asset is Linux x86_64; override for another architecture.
ARG CAMOUFOX_BROWSER=official/stable/159.0-beta.43-9315ff33

COPY requirements.txt .
COPY browser_preflight.py ./
# Fetch and runtime must resolve the same browser installation. Verify fetch
# output explicitly: a successful command alone does not prove the binary exists.
RUN mkdir -p "$XDG_CACHE_HOME" "$TMPDIR" \
    && pip install --no-cache-dir -r requirements.txt \
    && python -m camoufox fetch "$CAMOUFOX_BROWSER" \
    && python -m camoufox set "$CAMOUFOX_BROWSER" \
    && python browser_preflight.py --expected-build "$CAMOUFOX_BROWSER" --write-manifest "$BROWSER_MANIFEST"

COPY app ./app
COPY web ./web
COPY Dockerfile entrypoint.sh release_info.py BUILD_INFO.json ./
RUN python release_info.py --verify && chmod +x entrypoint.sh

EXPOSE 9988

ENTRYPOINT ["/usr/bin/dumb-init", "--", "./entrypoint.sh"]
