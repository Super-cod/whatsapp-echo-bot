# One container per customer: that customer's tools (MCP servers) and their own browser,
# working only on their own folder. Build:  .\agent sandbox-build
FROM python:3.12-slim

ENV PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright

# Tool servers + the browser are installed into the image, so nothing is downloaded at runtime.
# Playwright must match the agent's version exactly (pyproject / .venv: 1.64.1).
RUN apt-get update \
 && apt-get install -y --no-install-recommends nodejs npm ca-certificates fonts-noto-core fonts-noto-color-emoji \
 && npm install -g @modelcontextprotocol/server-filesystem \
 && pip install mcp-server-fetch playwright==1.64.1 \
 && python -m playwright install --with-deps chromium \
 && npm cache clean --force \
 && rm -rf /var/lib/apt/lists/* /root/.npm /root/.cache

# Unprivileged user; the customer's folder is mounted at /workspace.
RUN useradd --create-home --uid 1000 agent && mkdir -p /workspace && chown agent:agent /workspace
USER agent
WORKDIR /workspace

# The customer's browser server, reachable only with their secret path (set by the agent).
EXPOSE 3000
CMD ["sh", "-c", "python -m playwright run-server --port 3000 --host 0.0.0.0 --path \"/${PW_SECRET:?}\" >/tmp/browser.log 2>&1 & exec sleep infinity"]
