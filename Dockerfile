# harbor.brahle.com/exoplanet-db/exoplanet-db — Exoplanet Database API & MCP server
# Python 3.15 on Debian trixie: OpenSSL 3.5, whose TLS client offers X25519MLKEM768.
# Pinned by index digest pushed 2026-11-27 (older than the 48-hour rule).
FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e AS build

COPY --from=ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv

WORKDIR /src
COPY pyproject.toml README.md uv.lock /src/
COPY src /src/src
COPY alembic.ini /src/alembic.ini
COPY alembic /src/alembic

# Dependencies resolve fresh at build time; --exclude-newer keeps out anything
# published in the last 48 hours.
RUN uv venv /opt/venv --python 3.15 \
 && uv pip install --python /opt/venv/bin/python --no-cache \
        --exclude-newer "$(date -u -d '48 hours ago' +%Y-%m-%dT%H:%M:%SZ)" . \
 && cp -r /src/src/exoplanet_db/portal/static /opt/venv/lib/python3.15/site-packages/exoplanet_db/portal/

FROM python:3.15.2-slim-trixie@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

RUN groupadd -r -g 10001 exoplanet && useradd -r -u 10001 -g exoplanet -d /app -s /usr/sbin/nologin exoplanet \
 && mkdir -p /app /tmp && chown exoplanet:exoplanet /app

COPY --from=build /opt/venv /opt/venv
COPY --from=build --chown=exoplanet:exoplanet /src/alembic.ini /app/alembic.ini
COPY --from=build --chown=exoplanet:exoplanet /src/alembic /app/alembic
COPY --from=build --chown=exoplanet:exoplanet /src/src/exoplanet_db/portal/static /app/static

ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
USER 10001:10001

EXPOSE 8000 9090

ENTRYPOINT []
CMD ["uvicorn", "exoplanet_db.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-keep-alive", "5"]
