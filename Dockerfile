# Chive with everything it needs: ffmpeg, yt-dlp and Deno.
#
#   docker build -t chive .
#   docker run --init -p 127.0.0.1:8765:8765 -v chive-config:/config -v ~/Downloads/Chive:/downloads chive
FROM python:3.13-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg tzdata \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY chive chive
COPY static static
# Writable for any user, so that "Update yt-dlp" works whoever runs it.
RUN python -m venv /opt/chive \
    && /opt/chive/bin/pip install --no-cache-dir . \
    && mkdir -p /config /downloads \
    && chmod -R a+rwX /opt/chive /config /downloads

# The container has to listen on all of its interfaces; what can reach it is up
# to -p. Chive has no password, so by default it only answers to this computer.
ENV PATH=/opt/chive/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    HOME=/config \
    CHIVE_HOST=0.0.0.0 \
    CHIVE_ALLOWED_HOSTS=localhost,127.0.0.1 \
    CHIVE_STATE_DIR=/config \
    CHIVE_DOWNLOAD_DIR=/downloads

WORKDIR /config
USER 1000:1000
EXPOSE 8765
VOLUME ["/config", "/downloads"]
HEALTHCHECK --interval=1m --timeout=10s --start-period=20s \
    CMD ["python", "-c", "import os, urllib.request as u; u.urlopen('http://127.0.0.1:' + os.environ.get('CHIVE_PORT', '8765') + '/')"]
CMD ["chive"]
