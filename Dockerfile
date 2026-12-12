# musicdedup with everything it needs: Python, fpcalc (Chromaprint) and ffmpeg.
# The default command runs the dashboard; any musicdedup command works in its place.
# See "Docker" in README.md.

# python:3.13-alpine (Alpine 3.25), pinned so the same commit always builds on the same base.
# Alpine rather than Debian: Debian's ffmpeg brings in Mesa and LLVM, tripling the image.
FROM python:3.13-alpine@sha256:b47659d21a60135f52f162f9a9234784dcef99bdbaf6cd57c8486bfd0eddb29d

LABEL org.opencontainers.image.title="musicdedup" \
      org.opencontainers.image.description="Find duplicate albums and tracks in a music library by their audio, and remove them safely." \
      org.opencontainers.image.source="https://github.com/JameZUK/MusicDeduplicator" \
      org.opencontainers.image.licenses="MIT"

RUN apk add --no-cache chromaprint ffmpeg tini

# Installed straight from the build context, so no copy of the source stays in the image.
RUN --mount=type=bind,source=.,target=/src,rw \
    pip install --no-cache-dir --root-user-action=ignore /src

# Runs as uid 1000 unless you pass --user (compose: user:) to match whoever owns the music.
# /data holds the plan, the fingerprint cache and the history; HOME and USER are set so
# that any uid works, even one with no entry in /etc/passwd.
RUN addgroup -g 1000 musicdedup \
 && adduser -u 1000 -G musicdedup -h /data -H -D musicdedup \
 && mkdir /data /music \
 && chown musicdedup:musicdedup /data
ENV HOME=/data \
    XDG_CACHE_HOME=/data/cache \
    XDG_STATE_HOME=/data/state \
    USER=musicdedup \
    LANG=C.UTF-8 \
    PYTHONUNBUFFERED=1
WORKDIR /data
USER 1000:1000

EXPOSE 8650
# Healthy once the dashboard answers at all (any status: with --auth authelia it refuses
# requests that don't come through the proxy, and that still means it's up).
HEALTHCHECK --interval=1m --timeout=5s --start-period=30s --start-interval=2s --retries=3 \
    CMD ["python", "-c", "import http.client as h; c = h.HTTPConnection('127.0.0.1', 8650, timeout=4); c.request('GET', '/'); c.getresponse()"]

# tini passes signals on (docker stop is immediate) and reaps the scan's child processes.
ENTRYPOINT ["tini", "--", "musicdedup"]
CMD ["serve", "/data/musicdedup-plan.json", "--host", "0.0.0.0", "--library", "/music", \
     "--move-to", "/music/.musicdedup-quarantine"]
