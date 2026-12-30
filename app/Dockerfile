# syntax=docker/dockerfile:1
# The server and its database in one container. The Supervisor starts it as root: run.sh gives up root for both programs.
ARG SERVER_IMAGE=ghcr.io/dnviti/household-assistant-server:0.1.1
FROM ${SERVER_IMAGE}
ARG VERSION=0.1.1
ARG ARCH=amd64
LABEL io.hass.type="app" io.hass.version="${VERSION}" io.hass.arch="${ARCH}" \
      org.opencontainers.image.title="Household Assistant"
USER root
# mariadb-client-core has my_print_defaults, which mariadb-install-db needs.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends mariadb-client-core mariadb-server-core \
 && rm -rf /var/lib/apt/lists/* /var/lib/mysql \
 && install -d -m 0700 -o 999 -g 999 /run/household
COPY run.sh announce.py /opt/app/
RUN chmod 0755 /opt/app/run.sh
ENV SECRETS_DIR=/data/secrets DATA_DIR=/data/server DB_SOCKET=/run/household/database.sock
CMD ["/opt/app/run.sh"]
