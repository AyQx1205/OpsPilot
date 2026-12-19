FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

RUN groupadd --gid 1001 opspilot \
    && useradd --uid 1001 --gid opspilot --create-home --shell /usr/sbin/nologin opspilot

COPY pyproject.toml README.md alembic.ini ./
COPY app ./app
COPY migrations ./migrations
COPY scripts ./scripts
COPY knowledge ./knowledge

RUN pip install --upgrade pip && pip install . \
    && mkdir -p /app/data && chown -R opspilot:opspilot /app

USER opspilot

EXPOSE 8000

CMD ["uvicorn", "app.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
