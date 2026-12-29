# Build from repository root:
#   docker build -f cloud/Dockerfile -t wisemem-saas .
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8080

RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --create-home --shell /usr/sbin/nologin wisemem

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src/ ./src/
COPY cloud/ ./cloud/

RUN pip install --no-cache-dir . "./cloud[postgres]" \
    && mkdir -p /data \
    && chown -R wisemem:wisemem /app /data

USER wisemem

EXPOSE 8080

CMD ["wisemem-saas", "--host", "0.0.0.0"]
