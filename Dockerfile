FROM ghcr.io/astral-sh/uv:0.13.9 AS uv
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app

COPY --from=uv /uv /usr/local/bin/uv
RUN groupadd --gid 10001 agent && useradd --uid 10001 --gid 10001 --no-create-home agent \
    && mkdir /app/data && chown -R agent:agent /app

COPY --chown=agent:agent pyproject.toml uv.lock profile.yaml ./
COPY --chown=agent:agent kwork_agent ./kwork_agent
USER agent
RUN uv sync --locked --no-dev --no-editable --no-cache

CMD ["/app/.venv/bin/python", "-m", "kwork_agent"]
