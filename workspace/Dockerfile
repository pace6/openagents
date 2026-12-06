# The Workspace as one Erawan app (erawan.yaml): the door (oauth2-proxy) on
# $PORT in front of the backend (uvicorn, 127.0.0.1:8000) and the web app (Next
# standalone, 127.0.0.1:3000). Postgres and Redis are Erawan add-ons; files
# live on the app's disk, at /data. One image serves any address: the web app is built
# against a placeholder that start.sh replaces with $PUBLIC_URL.
#
#   cd workspace && erawan deploy . --name pixelteam-workspace   (README-erawan.md)

FROM node:20-bookworm-slim AS web
WORKDIR /web
ENV NEXT_PUBLIC_API_URL=https://workspace-public-url.invalid \
    NEXT_PUBLIC_DOOR_LOGIN=1 NEXT_TELEMETRY_DISABLED=1
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build \
 && mkdir -p .next/standalone/.next \
 && cp -r .next/static .next/standalone/.next/static \
 && cp -r public .next/standalone/public

FROM quay.io/oauth2-proxy/oauth2-proxy:v7.15.5 AS door

FROM python:3.12-slim-trixie AS workspace-packages
WORKDIR /app
COPY backend/requirements.txt backend/requirements.production.lock ./
RUN pip install --no-cache-dir -r requirements.txt -c requirements.production.lock 'PyYAML>=6.0'
# A point release can update ffmpeg even if trixie-security hasn't changed.
ADD https://deb.debian.org/debian/dists/trixie/InRelease /tmp/trixie.InRelease
ADD https://deb.debian.org/debian-security/dists/trixie-security/InRelease /tmp/trixie-security.InRelease
RUN set -eu; \
    sed -i 's|http://deb.debian.org|https://deb.debian.org|g' /etc/apt/sources.list.d/debian.sources; \
    apt-get -o APT::Update::Error-Mode=any update; \
    for suite in trixie trixie-security; do \
        cmp "/tmp/${suite}.InRelease" /var/lib/apt/lists/*_dists_${suite}_InRelease; \
    done; \
    newest=''; \
    for version in $(apt-cache madison ffmpeg | awk -F '|' '$3 ~ / trixie(-security)?\/main / { print $2 }'); do \
        if [ -z "$newest" ] || dpkg --compare-versions "$version" gt "$newest"; then newest="$version"; fi; \
    done; \
    test -n "$newest"; \
    apt-get install -y --no-install-recommends libpq5 ffmpeg util-linux; \
    installed="$(dpkg-query -W -f='${Version}' ffmpeg)"; \
    printf 'ffmpeg installed=%s newest(trixie+trixie-security)=%s\n' "$installed" "$newest"; \
    test "$installed" = "$newest"; \
    echo 'PASS: installed ffmpeg matches the newest Debian version'; \
    rm -rf /var/lib/apt/lists/* /tmp/trixie*.InRelease

FROM workspace-packages
COPY backend/app/ ./app/
COPY backend/alembic/ ./alembic/
COPY backend/scripts/check_knowledge_nul.py ./scripts/
COPY backend/openagents/ ./openagents/
COPY backend/cloud_providers/ ./cloud_providers/
COPY backend/registry/ ./registry/
COPY backend/alembic.ini ./
COPY --from=node:20-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=web /web/.next/standalone /web
COPY --from=door /bin/oauth2-proxy /usr/local/bin/oauth2-proxy
COPY start.sh /start.sh
RUN chmod +x /start.sh && useradd -u 1000 -m app && chown -R app /web
USER 1000
ENV PYTHONPATH=/app PYTHONUNBUFFERED=1 PORT=8080
EXPOSE 8080
CMD ["/start.sh"]
