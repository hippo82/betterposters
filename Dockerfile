# --- web: build the GUI bundle (Node never reaches the runtime image) --------
FROM node:24-alpine AS web

WORKDIR /web

# Install dependencies from the lockfile first, so a source-only change does
# not re-download the tree.
COPY web/package.json web/pnpm-lock.yaml ./
RUN npm install --global --no-fund --no-audit pnpm@10.34.9 \
    && pnpm install --frozen-lockfile

COPY web/ ./
RUN pnpm build

# --- runtime: Python only, no Node, no toolchain ----------------------------
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1
# Absolute by default: the entrypoint only chowns /app/data, so a relative
# DB_PATH would leave the lock file unwritable for PUID after a bare
# `docker run` (compose sets its own value).
ENV DB_PATH=/app/data/betterposters.db

WORKDIR /app

COPY *.py ./
COPY app/ ./app/
# The SPA goes next to main.py, where config.GUI_DIST looks for it.
COPY --from=web /web/dist ./gui_dist

RUN pip install --no-cache-dir requests python-dotenv \
    && mkdir -p /app/data

# REST API and the web GUI. Either may be disabled; the healthcheck tries both.
EXPOSE 8080 8081

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "/app/healthcheck.py"]

# entrypoint drops to PUID:PGID (env) before running main.py
ENTRYPOINT ["python", "/app/entrypoint.py"]
