# syntax=docker/dockerfile:1
# Everything is pinned by hash: it is updated on purpose, never by itself.
# On amd64 Bun is the "baseline" build, because small home servers often have no AVX2.
ARG TARGETARCH

FROM scratch AS bun-amd64
ADD --checksum=sha256:95e57eecbe15d4570b0353bad0e9eee33656c8a4e533aee867781adbe2da701d \
    https://github.com/oven-sh/bun/releases/download/bun-v1.5.0/bun-linux-x64-baseline.zip /bun.zip

FROM scratch AS bun-arm64
ADD --checksum=sha256:24f0230bcb70747cf48920197a22ba4e057d67636381a3a764b6a77f7062f159 \
    https://github.com/oven-sh/bun/releases/download/bun-v1.5.0/bun-linux-aarch64.zip /bun.zip

FROM bun-${TARGETARCH} AS bun

FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f AS omp
COPY --from=bun /bun.zip /tmp/bun.zip
RUN python -m zipfile -e /tmp/bun.zip /tmp && install -m 0755 /tmp/bun-linux-*/bun /usr/local/bin/bun
WORKDIR /opt/omp
COPY omp/package.json omp/bun.lock ./
# bun.lock holds the hash of every package; no install script is run.
RUN bun install --frozen-lockfile --production --ignore-scripts

FROM python:3.13-slim-trixie@sha256:8ecf205d1da0963036b80808e1d91b2a92c6eb305ecf9e663b5b4934e33d0f1f
LABEL org.opencontainers.image.title="Household Assistant server" \
      org.opencontainers.image.source="https://github.com/dnviti/ha-household-assistant" \
      org.opencontainers.image.licenses="MIT"
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openssl poppler-utils tzdata \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir --no-compile --require-hashes --only-binary :all: -r requirements.txt
COPY --from=omp /usr/local/bin/bun /usr/local/bin/bun
COPY --from=omp /opt/omp /opt/omp
COPY household_server ./household_server
# /secrets and /data belong to the server: new Docker volumes take their owner from here. 999 is also the user of the MariaDB image.
RUN python -m compileall -q household_server \
 && printf '#!/bin/sh\nexec python -m household_server.pairing "$@"\n' > /usr/local/bin/household-pairing \
 && chmod 0755 /usr/local/bin/household-pairing \
 && groupadd --gid 999 household \
 && useradd --uid 999 --gid 999 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin household \
 && install -d -m 0700 -o 999 -g 999 /secrets /data
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
USER 999:999
EXPOSE 8765
HEALTHCHECK --start-period=60s --start-interval=3s --interval=60s --timeout=10s --retries=3 CMD ["python", "-m", "household_server.health"]
CMD ["python", "-m", "household_server"]
