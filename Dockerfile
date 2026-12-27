FROM python:3.12-slim AS runtime

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UVICORN_WORKERS=4 \
    TRUSTED_PROXY_IPS=""

RUN addgroup --system app && adduser --system --ingroup app app

COPY pyproject.toml ./
RUN pip install --no-cache-dir .

COPY --chown=app:app app ./app
COPY --chown=app:app alembic.ini ./
COPY --chown=app:app alembic ./alembic

USER app

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)"

CMD ["sh", "-c", "case \",${TRUSTED_PROXY_IPS},\" in *,\\*,*) echo 'TRUSTED_PROXY_IPS cannot contain *' >&2; exit 1;; esac; exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers \"${UVICORN_WORKERS:-4}\" --no-access-log --proxy-headers --forwarded-allow-ips \"${TRUSTED_PROXY_IPS:-}\""]

FROM runtime AS test

USER root
COPY pyproject.toml ./
RUN pip install --no-cache-dir ".[dev,loadtest]"
USER app
