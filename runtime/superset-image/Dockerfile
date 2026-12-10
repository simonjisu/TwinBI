FROM apache/superset:6.1.0@sha256:d4bc02540ccd550acf71ca346bca2ef7938913917fe97ac76653cf7d2119589a

USER root
COPY requirements.lock /tmp/requirements.lock
RUN uv pip install --python /app/.venv/bin/python --no-cache \
        --require-hashes -r /tmp/requirements.lock \
    && rm /tmp/requirements.lock

# Keep Gunicorn as PID 1 so the inherited command receives SIGTERM directly.
RUN /app/.venv/bin/python - <<'PY'
from hashlib import sha256
from pathlib import Path

path = Path("/app/docker/entrypoints/run-server.sh")
data = path.read_bytes()
if sha256(data).hexdigest() != "d1ca5a1efc4c95db69d62c4670307eae7f3357f66f91c6ed037aa97bf8e44fbf":
    raise SystemExit("Unexpected Superset startup script")
path.write_bytes(data.replace(b"\ngunicorn ", b"\nexec gunicorn ", 1))
PY
USER superset
