FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --no-deps -e .

# The database and supplier list live on a mounted volume.
RUN useradd --create-home --uid 10001 agent \
    && mkdir -p /data \
    && chown -R agent:agent /data /app
USER agent

ENV DATABASE_PATH=/data/procurement.db \
    SUPPLIERS_PATH=/data/suppliers.csv \
    CATALOG_OUTPUT_DIR=/data/quotes

VOLUME ["/data"]

# Fails while the database is unreachable or the config is broken.
HEALTHCHECK --interval=5m --timeout=30s --start-period=20s --retries=3 \
    CMD ["python", "-m", "procurement", "status"]

ENTRYPOINT ["python", "-m", "procurement"]
CMD ["run"]
