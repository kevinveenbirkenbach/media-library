FROM python:3.12-slim

ARG APP_UID

WORKDIR /opt/media-library
COPY LICENSE pyproject.toml README.md requirements.lock ./
COPY src ./src
RUN : "${APP_UID:?set the APP_UID build arg to the UID and GID the app runs as}" \
  && pip install --no-cache-dir --require-hashes -r requirements.lock \
  && pip install --no-cache-dir --no-deps . \
  && groupadd --system --gid "${APP_UID}" media-library \
  && useradd --system --uid "${APP_UID}" --gid "${APP_UID}" --no-create-home --home-dir /nonexistent \
     --shell /usr/sbin/nologin media-library \
  && mkdir -p /data && chown "${APP_UID}:${APP_UID}" /data

USER ${APP_UID}:${APP_UID}
ENV MALLOC_ARENA_MAX=2
HEALTHCHECK --interval=10s --timeout=3s --start-period=30s --retries=6 \
  CMD exec python -I -m media_library.health "$ML_PORT"
CMD ["sh", "-c", "exec media-library serve --host \"${ML_HOST:?set ML_HOST, the address the app listens on}\" --port \"${ML_PORT:?set ML_PORT, the port the app listens on}\""]
