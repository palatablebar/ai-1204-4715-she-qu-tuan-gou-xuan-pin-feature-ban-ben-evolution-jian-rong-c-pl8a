FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app/src \
    MESH_HOST=0.0.0.0 \
    MESH_PORT=8000 \
    MESH_DB_PATH=/app/data/mesh_vault.sqlite3 \
    MESH_POLICY_PATH=/app/configs/mesh_policy.json

WORKDIR /app

COPY configs/ /app/configs/
COPY sample_data/ /app/sample_data/
COPY src/ /app/src/
COPY tests/ /app/tests/
COPY docs/ /app/docs/
COPY pyproject.toml requirements.txt README.md /app/

RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=15s --timeout=5s --start-period=5s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["python3", "-m", "grocery_feat_mesh.server"]
