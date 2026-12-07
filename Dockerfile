FROM python:3.12-slim

ARG APP_UID

WORKDIR /opt/media-library
COPY pyproject.toml README.md requirements.lock ./
COPY src ./src
RUN : "${APP_UID:?set the APP_UID build arg to the UID and GID the app runs as}" \
  && pip install --no-cache-dir --require-hashes -r requirements.lock \
  && pip install --no-cache-dir --no-deps . \
  && groupadd --system --gid "${APP_UID}" media-library \
  && useradd --system --uid "${APP_UID}" --gid "${APP_UID}" --no-create-home --home-dir /nonexistent \
     --shell /usr/sbin/nologin media-library \
  && mkdir -p /data && chown "${APP_UID}:${APP_UID}" /data

USER ${APP_UID}:${APP_UID}
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=6 \
  CMD ["python", "-c", "import urllib.request, sys; urllib.request.urlopen('http://127.0.0.1:8080/static/app.css', timeout=2)"]
CMD ["media-library", "serve", "--host", "0.0.0.0", "--port", "8080"]
