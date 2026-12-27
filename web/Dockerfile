# syntax=docker/dockerfile:1
FROM python:3.13-slim-bookworm

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN --mount=from=ghcr.io/astral-sh/uv:0.13.9,source=/uv,target=/usr/local/bin/uv \
    uv sync --locked --no-dev --no-install-project --no-python-downloads --no-cache

ENV EASYAFK_ENV=production \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY manage.py ./
COPY config/ config/
COPY accounts/ accounts/
COPY billing/ billing/
COPY operations/ operations/
COPY support/ support/
COPY preferences/ preferences/
COPY templates/ templates/
COPY static/ static/
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /app easyafk \
    && mkdir downloads staticfiles && chown easyafk:easyafk staticfiles
USER easyafk

EXPOSE 8000
CMD ["/bin/sh", "-ec", "python manage.py check --deploy && python manage.py collectstatic --noinput && python manage.py migrate --noinput && exec gunicorn config.wsgi:application --bind 0.0.0.0:8000 --workers 2 --threads 4 --no-control-socket"]
