FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    BSR_HOST=0.0.0.0 \
    BSR_PORT=8000 \
    BSR_DB_PATH=/app/data/biogas_strain_recall.sqlite3 \
    BSR_CONFIG_DIR=/app/configs \
    BSR_SAMPLE_DIR=/app/sample_data \
    BSR_EXPORT_DIR=/app/data/exports

WORKDIR /app

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY docs ./docs
COPY src ./src
COPY tests ./tests

RUN mkdir -p /app/data/exports

EXPOSE 8000

HEALTHCHECK --interval=10s --timeout=3s --start-period=3s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "biogas_strain_recall.server"]
