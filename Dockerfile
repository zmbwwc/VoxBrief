FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --no-cache
COPY src/ src/
RUN uv sync --frozen --no-dev --no-editable --no-cache
COPY alembic.ini ./
COPY migrations/ migrations/
RUN mkdir data && chown 10001:10001 data

USER 10001:10001
CMD ["uvicorn", "voxbrief.main:app", "--host", "0.0.0.0", "--port", "8000"]
