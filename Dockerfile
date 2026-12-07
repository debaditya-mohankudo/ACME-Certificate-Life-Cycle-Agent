# ── Stage 0: runtime-deps ─────────────────────────────────────────────────────
# Runtime dependencies only (no dev group, no extras unless asked for).
# Optional extras (LLM provider, DNS provider, spiffe) are opt-in at build time:
#   docker build --build-arg UV_EXTRAS="--extra llm-anthropic --extra dns-cloudflare" ...
FROM python:3.12-slim AS runtime-deps

COPY --from=ghcr.io/astral-sh/uv:0.8.22 /uv /bin/uv

WORKDIR /app

ARG UV_EXTRAS=""
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project ${UV_EXTRAS}


# ── Stage 1: base ─────────────────────────────────────────────────────────────
# Installs all Python dependencies (shared by all stages).
FROM python:3.12-slim AS base

COPY --from=ghcr.io/astral-sh/uv:0.8.22 /uv /bin/uv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --group dev --no-install-project


# ── Stage 2: test-runner ──────────────────────────────────────────────────────
# Runs unit tests during the image build.  The build fails here if any test
# fails — the production stage is unreachable until all tests pass.
FROM base AS test-runner

COPY . .

# Provide a dummy key so the settings singleton initialises without error;
# unit tests mock all LLM calls and never actually reach the API.
ENV ANTHROPIC_API_KEY=dummy-build-key

RUN uv run pytest tests/test_unit_acme.py -v


# ── Stage 3: production ───────────────────────────────────────────────────────
# Long-running daemon that renews certs on a daily schedule.
# Only reachable when the test-runner stage above has succeeded.
# Built from a clean base: runtime venv only, no uv, no dev dependencies.
FROM python:3.12-slim AS production

WORKDIR /app

COPY --from=runtime-deps /app/.venv /app/.venv
ENV PATH="/app/.venv/bin:$PATH"

# Copy only application source from the tested stage (tests excluded).
COPY --from=test-runner /app/agent   ./agent
COPY --from=test-runner /app/acme    ./acme
COPY --from=test-runner /app/llm     ./llm
COPY --from=test-runner /app/storage ./storage
COPY --from=test-runner /app/config.py /app/logger.py /app/main.py ./

# Import smoke test: the build fails if any runtime module is missing from the
# COPY list above (this is what would have caught logger.py).
RUN ANTHROPIC_API_KEY=dummy-build-key python -c "import main" \
    && ANTHROPIC_API_KEY=dummy-build-key python main.py --help >/dev/null

# Redirect persistent data to /data/ — mount a named volume here so certs and
# the ACME account key survive container restarts.
ENV CERT_STORE_PATH=/data/certs
ENV ACCOUNT_KEY_PATH=/data/account.key

# Non-root user.  Port 80 binding is granted at runtime via NET_BIND_SERVICE
# (see docker-compose.yml cap_add) — no root required inside the container.
RUN useradd -r -u 1001 -M -s /sbin/nologin acme \
    && mkdir -p /data/certs \
    && chown -R 1001 /data

USER 1001

# Port 80 is used by the HTTP-01 standalone challenge server (temporary, during
# each renewal window). Map the host's port 80 to this port via docker-compose.
EXPOSE 80

ENTRYPOINT ["python", "main.py"]
CMD ["--schedule"]


# ── Stage 4: test ─────────────────────────────────────────────────────────────
# Explicit test runner for CI / docker-compose.pebble.yml.
# Default CMD runs unit tests only; pass explicit args for integration tests.
FROM base AS test

COPY . .

ENTRYPOINT []
CMD ["uv", "run", "pytest", "-v", "-n", "auto", "-m", "not integration"]
