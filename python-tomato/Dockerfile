FROM ghcr.io/astral-sh/uv:0.14.0 AS uv

FROM python:3.12-slim-bookworm AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-default-groups
COPY apps/gateway/encoder_files.py ./
RUN .venv/bin/python encoder_files.py /app/encoder

FROM python:3.12-slim-bookworm
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --system --uid 10001 --no-create-home tomato
COPY --from=build /app/.venv ./.venv
COPY --from=build /app/encoder ./encoder
COPY alembic.ini ./
COPY migrations ./migrations
COPY shared ./shared
COPY apps ./apps
COPY vercel.sh ./
USER tomato
EXPOSE 8000
# No default command: Compose names one entrypoint per service.
CMD ["python", "-c", "raise SystemExit('Choose a service, for example: python -m apps.gateway')"]
