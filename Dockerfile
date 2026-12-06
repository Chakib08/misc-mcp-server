# misc-mcp server image.
#   docker build -t misc-mcp .
#   docker run -i --rm --network host -v ~/.ssh:/home/mcp/.ssh:ro -v misc-mcp-data:/data misc-mcp
# See README "Docker" for config, adb and HTTP mode.
FROM python:3.12-slim-bookworm

# openssh-client: `ssh -G` / `ssh-keygen` (alias resolution, known_hosts lookups)
# adb:            adb client (talks to the host adb server with --network host, or runs its own)
# tini:           PID 1 that forwards signals and reaps children
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client adb tini ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Non-root user. Match UID/GID to your host user so mounted ~/.ssh keys are readable:
#   docker build --build-arg UID=$(id -u) --build-arg GID=$(id -g) -t misc-mcp .
ARG UID=1000
ARG GID=1000
RUN groupadd -g ${GID} mcp && useradd -m -u ${UID} -g ${GID} -s /bin/bash mcp \
 && mkdir -p /data /config /workspace && chown mcp:mcp /data /config /workspace

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir . && rm -rf /app/src

ENV PYTHONUNBUFFERED=1 \
    MISC_MCP_CONFIG=/config/config.yaml \
    MISC_MCP_KNOWN_HOSTS=/data/known_hosts

USER mcp
WORKDIR /workspace
VOLUME ["/data"]

# Default transport is stdio (the MCP client launches `docker run -i ...`).
# For a long-running network server: append `--transport streamable-http --host 0.0.0.0 --port 8765`.
ENTRYPOINT ["tini", "--", "misc-mcp"]
