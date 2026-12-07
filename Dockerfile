# Stage 1: Build React + MapLibre + HLS.js frontend
FROM node:22-slim AS frontend-builder
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Python 3.12 + Picogrid ECN runtime + FastAPI
FROM python:3.12-slim AS runtime
WORKDIR /app/backend

RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev

COPY backend/ecn_el_segundo ./ecn_el_segundo
COPY --from=frontend-builder /app/frontend/dist /app/frontend/dist

ENV PYTHONUNBUFFERED=1
EXPOSE 8000

CMD ["uv", "run", "--no-sync", "uvicorn", "ecn_el_segundo.server:app", "--host", "0.0.0.0", "--port", "8000"]
