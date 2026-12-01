# One image for both processes: `discord-agent run discord` (default) or
# `discord-agent-tools`. The instance lives in a volume at /var/lib/discord-agent.
ARG PYTHON=python:3.13-slim-trixie
ARG NODE=node:22-trixie-slim

FROM ghcr.io/astral-sh/uv:0.13 AS uv

FROM ${PYTHON} AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM ${NODE} AS node

FROM ${PYTHON}
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && apt-get update && apt-get install -y --no-install-recommends bubblewrap socat ripgrep git \
    && rm -rf /var/lib/apt/lists/* && useradd --create-home --uid 10001 agent
WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci --omit=optional && npm cache clean --force
COPY extensions ./extensions
COPY --from=build /opt/venv /opt/venv
COPY --from=build /app/src ./src
ARG DAGENT_BUILD=""
ENV PATH=/opt/venv/bin:/app/node_modules/.bin:$PATH PYTHONUNBUFFERED=1 \
    DAGENT_HOME=/var/lib/discord-agent DAGENT_BUILD=${DAGENT_BUILD}
USER agent
VOLUME ["/var/lib/discord-agent"]
EXPOSE 8765
ENTRYPOINT ["discord-agent"]
CMD ["run", "discord"]
