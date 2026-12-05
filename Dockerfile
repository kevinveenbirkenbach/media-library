FROM python:3.12-slim

WORKDIR /opt/media-library
COPY pyproject.toml README.md requirements.lock ./
COPY src ./src
RUN pip install --no-cache-dir --require-hashes -r requirements.lock \
  && pip install --no-cache-dir --no-deps . \
  && mkdir -p /data && chown nobody:nogroup /data

USER nobody
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --retries=6 \
  CMD ["python", "-c", "import urllib.request, sys; urllib.request.urlopen('http://127.0.0.1:8080/static/app.css', timeout=2)"]
CMD ["media-library", "serve", "--host", "0.0.0.0", "--port", "8080"]
