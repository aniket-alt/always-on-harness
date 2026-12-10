FROM python:3.13-slim

# Node is here only because the Claude Code CLI ships as an npm package.
RUN apt-get update \
 && apt-get install -y --no-install-recommends curl ca-certificates git \
 && curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
 && apt-get install -y --no-install-recommends nodejs \
 && npm install -g @anthropic-ai/claude-code \
 && apt-get purge -y curl && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY . /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    HARNESS_DB=/app/var/harness.db \
    HARNESS_AGENT_DIR=/app/agent

# No dependencies to install: the harness is stdlib-only.
CMD ["python3", "-m", "harness.worker"]
