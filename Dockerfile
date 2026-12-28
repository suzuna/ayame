# Dependabot reads only FROM lines, so uv has one too.
FROM ghcr.io/astral-sh/uv:0.13.17 AS uv

FROM python:3.15.3-slim-trixie

COPY --from=uv /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --no-install-project

COPY src ./src
RUN uv sync --locked --no-dev

ENV PATH="/app/.venv/bin:$PATH"

RUN useradd --system --uid 1000 --no-create-home ayame \
    && mkdir -p /data /config \
    && chown ayame /data

USER ayame
EXPOSE 8080
VOLUME ["/data"]

ENTRYPOINT ["ayame"]
CMD ["serve"]
