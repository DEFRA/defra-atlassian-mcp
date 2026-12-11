# Set default values for build arguments
ARG PORT=8085
ARG PORT_DEBUG=8086

FROM defradigital/python-development:2.5.0-python3.14.3 AS development

ENV PATH="/home/nonroot/.venv/bin:${PATH}"
ENV LOG_CONFIG="logging-dev.json"

WORKDIR /home/nonroot

COPY --chown=nonroot:nonroot pyproject.toml .
COPY --chown=nonroot:nonroot README.md .
COPY --chown=nonroot:nonroot uv.lock .
COPY --chown=nonroot:nonroot app/ ./app/

RUN --mount=type=cache,target=/home/nonroot/.cache/uv,uid=1000,gid=1000 \
    uv sync --locked --link-mode=copy --extra http

COPY --chown=nonroot:nonroot logging-dev.json .

ARG PORT=8085
ARG PORT_DEBUG=8086
ENV PORT=${PORT}
EXPOSE ${PORT} ${PORT_DEBUG}

ENTRYPOINT [ "defra-atlassian-mcp-http"]

# The base development image with nothing installed, used only as the source
# of the uv binary. Mounting uv from `development` instead would force that
# whole stage (http extra and dev group) to build first.
FROM defradigital/python-development:2.5.0-python3.14.3 AS uv

# stdio MCP server for a local MCP client: core dependencies only (no http
# extra), no port, no curl. Build with --target stdio and run with
# `docker run -i --rm --env-file <file> <image>` -- -i keeps stdin open, and
# never -t, since a TTY would corrupt the JSON-RPC stream on stdout.
#
# Must stay ABOVE the production stage: the CDP build action builds the last
# stage in this file, which has to remain the HTTP server.
FROM defradigital/python:2.5.0-python3.14.3 AS stdio

ENV PATH="/home/nonroot/.venv/bin:${PATH}"

WORKDIR /home/nonroot

COPY --chown=nonroot:nonroot pyproject.toml .
COPY --chown=nonroot:nonroot README.md .
COPY --chown=nonroot:nonroot uv.lock .
COPY --chown=nonroot:nonroot app/ ./app/

RUN --mount=type=cache,target=/home/nonroot/.cache/uv,uid=1000,gid=1000 \
    --mount=from=uv,source=/home/nonroot/.local/bin/uv,target=/home/nonroot/.local/bin/uv \
    uv sync --locked --compile-bytecode --link-mode=copy --no-dev

ENTRYPOINT [ "defra-atlassian-mcp" ]

FROM defradigital/python:2.5.0-python3.14.3 AS production

ENV PATH="/home/nonroot/.venv/bin:${PATH}"
ENV LOG_CONFIG="logging.json"

USER root

RUN apt-get update && \
    apt-get install -y --no-install-recommends curl && \
    rm -rf /var/lib/apt/lists/*

USER nonroot

WORKDIR /home/nonroot

COPY --from=development /home/nonroot/pyproject.toml .
COPY --chown=nonroot:nonroot README.md .
COPY --from=development /home/nonroot/uv.lock .
COPY --from=development /home/nonroot/app ./app

COPY logging.json .

RUN --mount=type=cache,target=/home/nonroot/.cache/uv,uid=1000,gid=1000 \
    --mount=from=development,source=/home/nonroot/.local/bin/uv,target=/home/nonroot/.local/bin/uv \
    uv sync --locked --compile-bytecode --link-mode=copy --no-dev --extra http

ARG PORT
ENV PORT=${PORT}
EXPOSE ${PORT}

ENTRYPOINT [ "defra-atlassian-mcp-http"]
