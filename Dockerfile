FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY pyproject.toml ./
COPY mediaman/ ./mediaman/
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir . gunicorn==26.0.0 \
    && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin mediaman \
    && install -d -m 0700 -o mediaman -g mediaman /data

USER mediaman
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "16", "--timeout", "120", "mediaman.wsgi:app"]
