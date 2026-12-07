FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.11.26 /uv /bin/uv
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app
RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin app
COPY pyproject.toml uv.lock .python-version ./
COPY telegram_backend ./telegram_backend
RUN uv sync --locked --no-dev --no-editable

COPY seed/content.example.json ./seed/
USER app
CMD ["uvicorn", "telegram_backend.main:app", "--host", "0.0.0.0", "--port", "8000"]
