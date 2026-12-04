FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/srv/herb/src \
    HERB_VAULT_FILE=/srv/herb/var/decoction_vault.sqlite3 \
    HERB_SNAPSHOT_DIR=/srv/herb/var/snapshots \
    HERB_POLICY_DIR=/srv/herb/configs \
    HERB_LISTEN_HOST=0.0.0.0 \
    HERB_LISTEN_PORT=8000

WORKDIR /srv/herb

COPY pyproject.toml requirements.txt README.md ./
COPY configs ./configs
COPY sample_data ./sample_data
COPY src ./src
COPY tests ./tests

RUN mkdir -p /srv/herb/var/snapshots

EXPOSE 8000

HEALTHCHECK --interval=20s --timeout=3s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)"

CMD ["python3", "-m", "herb_decoction_query", "listen", "--bind", "0.0.0.0", "--port", "8000"]
