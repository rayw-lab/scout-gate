FROM debian:bookworm-slim

# Chromium on a virtual X display, watched over noVNC, driven over CDP.
RUN apt-get update \
  && apt-get install -y --no-install-recommends \
    ca-certificates \
    chromium \
    fluxbox \
    fonts-liberation2 \
    fonts-noto-cjk \
    fonts-noto-color-emoji \
    novnc \
    python3 \
    websockify \
    x11-xkb-utils \
    x11vnc \
    xkb-data \
    xvfb \
  && rm -rf /var/lib/apt/lists/*

COPY entrypoint.sh /usr/local/bin/browser-entrypoint
COPY cdp_relay.py /usr/local/bin/cdp-relay
RUN chmod +x /usr/local/bin/browser-entrypoint /usr/local/bin/cdp-relay

EXPOSE 6080 9223
ENTRYPOINT ["/usr/local/bin/browser-entrypoint"]
