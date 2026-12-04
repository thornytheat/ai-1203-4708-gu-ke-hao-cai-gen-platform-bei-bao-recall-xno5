FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv/surgical_kit/src \
    KIT_VAULT_DB=/srv/surgical_kit/var/sterile_dispatch.sqlite3 \
    KIT_EXPORT_DIR=/srv/surgical_kit/var/dispatch_receipts \
    KIT_API_PORT=8000

WORKDIR /srv/surgical_kit

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /srv/surgical_kit/var/dispatch_receipts

EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2).read()"

CMD ["python3", "-m", "surgical_kit_recall", "run-server", "--host", "0.0.0.0", "--port", "8000"]
