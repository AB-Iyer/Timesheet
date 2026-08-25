# syntax=docker/dockerfile:1
FROM python:3.11-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# Dependencies first so a code change does not re-resolve the environment.
COPY pyproject.toml ./
RUN pip install --upgrade pip && pip install "psycopg[binary]>=3.2" && pip install -e . 2>/dev/null || true

COPY . .
RUN pip install -e .

# Runs unprivileged (NFR-4, least privilege).
RUN useradd --create-home --uid 10001 kalo && chown -R kalo:kalo /app
USER kalo

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import httpx,sys; sys.exit(0 if httpx.get('http://localhost:8000/health', timeout=3).status_code==200 else 1)"

CMD ["uvicorn", "apps.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
