FROM python:3.12.16-alpine3.23 AS build_backend
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/

WORKDIR /app

# Install dependencies
COPY uv.lock .
COPY pyproject.toml .
COPY sdk/pyproject.toml sdk/
RUN uv sync --no-dev --locked --compile-bytecode --no-install-project

COPY src/firetower .

# Install the backend itself
COPY pyproject.toml .
COPY manage.py .
COPY README.md .
COPY src/ src/
RUN uv sync --group prod --no-dev --locked --compile-bytecode --no-editable

# Build Django-side static file bundle
RUN uv run --no-sync manage.py collectstatic --no-input

FROM node:22-alpine AS build_frontend

WORKDIR /app
COPY frontend/pnpm-lock.yaml .
COPY frontend/pnpm-workspace.yaml .
COPY frontend/package.json .
RUN corepack enable && pnpm install --frozen-lockfile

COPY frontend/tsconfig*.json ./
COPY frontend/vite.config.ts .
COPY frontend/index.html .
COPY frontend/env.ts .
COPY frontend/public ./public/
COPY frontend/scripts ./scripts/
COPY frontend/src ./src/

ENV VITE_API_URL="/api"

RUN --mount=type=secret,id=sentry_auth_token \
    SENTRY_AUTH_TOKEN="$(cat /run/secrets/sentry_auth_token 2>/dev/null || true)"; \
    export SENTRY_AUTH_TOKEN; \
    if [ -z "$SENTRY_AUTH_TOKEN" ]; then \
        echo "WARNING: SENTRY_AUTH_TOKEN empty -- skipping source map upload"; \
    fi; \
    pnpm run build && \
    find dist -name '*.map' -delete

FROM nginx:1.31.9-alpine3.24

RUN chown 101:101 -R /var/cache/nginx/ /var/log/nginx/
RUN touch /run/nginx.pid && chown 101:101 /run/nginx.pid
USER 101

COPY --from=build_frontend --chown=101 /app/dist /app/static
COPY --from=build_backend --chown=101 /app/static/backend /app/static/backend

COPY ./nginx.conf /etc/nginx/nginx.conf
