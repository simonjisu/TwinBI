FROM python:3.12.11-slim-bookworm@sha256:519591d6871b7bc437060736b9f7456b8731f1499a57e22e6c285135ae657bf7

WORKDIR /app
COPY requirements.lock .
RUN python -m pip install --no-cache-dir --require-hashes -r requirements.lock
COPY importer.py .
COPY validate_m2_6_worker.py .
RUN mkdir /exchange \
    && chown 65532:65532 /exchange \
    && python -c "import duckdb; duckdb.sql(\"COPY (SELECT 1 AS order_id, 'Seoul' AS region, 125.50::DECIMAL(10,2) AS revenue UNION ALL SELECT 2, 'Busan', 75.25) TO '/app/tiny.parquet' (FORMAT PARQUET)\")"

USER 65532:65532
CMD ["python", "importer.py"]
