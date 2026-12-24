FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock LICENSE ./
RUN uv sync --locked --no-dev --extra browser --no-install-project
COPY src/ src/
RUN uv sync --locked --no-dev --extra browser --no-editable
ARG BOSS_STORAGE_BACKEND=file
COPY deploy/postgres/requirements.txt /tmp/postgres.txt
RUN case "$BOSS_STORAGE_BACKEND" in \
    postgres|supabase) uv pip install -r /tmp/postgres.txt ;; \
    file|connector) : ;; \
    *) exit 1 ;; esac

FROM build AS browser-build
RUN uv sync --locked --inexact --no-dev --extra browser --extra qr --no-editable

FROM python:3.12-slim-bookworm AS base
ENV PATH="/app/.venv/bin:$PATH" BOSS_DATA_DIR=/data
WORKDIR /app
RUN useradd --create-home --uid 10001 recruiter \
    && install -d -m 0700 -o recruiter -g recruiter /data
COPY deploy/docker/serve.py ./serve.py
HEALTHCHECK --interval=30s --start-period=30s --timeout=5s --retries=3 \
    CMD ["python", "-I", "/app/serve.py", "--healthcheck"]

FROM base AS cloud-browser
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
COPY --from=browser-build /app/.venv /app/.venv
RUN playwright install --with-deps --no-shell chromium \
    && apt-get update \
    && apt-get install -y --no-install-recommends xvfb xauth fonts-noto-cjk libzbar0 \
    && python -I -c 'from pyzbar.pyzbar import decode' \
    && rm -rf /var/lib/apt/lists/*
USER recruiter
ENTRYPOINT ["xvfb-run", "-a", "-s", "-screen 0 1440x900x24 -nolisten tcp", "python", "-I", "/app/serve.py", "--cloud-browser"]

FROM base AS local
COPY --from=build /app/.venv /app/.venv
ARG BOSS_VOLUME_INIT_USER=recruiter
USER ${BOSS_VOLUME_INIT_USER}
ENTRYPOINT ["python", "-I", "/app/serve.py"]
