FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim
WORKDIR /srv/backend
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
ENV PATH="/srv/backend/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
COPY app/ app/
COPY alembic/ alembic/
COPY alembic.ini ./
COPY scripts/create_admin.py scripts/backup.py scripts/
RUN cp app/local_secrets.example.py app/local_secrets.py && mkdir data && chown 10001:10001 data
USER 10001:10001
CMD ["uvicorn","app.main:app","--host","0.0.0.0","--port","8000","--workers","1","--no-proxy-headers"]
