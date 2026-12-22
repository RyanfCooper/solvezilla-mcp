FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    MCP_HOST=0.0.0.0 \
    MCP_PORT=8724 \
    MCP_MAX_CONCURRENCY=2 \
    MCP_RATE_LIMIT_RPM=30 \
    MCP_WORKER_MEM_MB=768

RUN groupadd --system --gid 10001 solvezilla && \
    useradd --system --uid 10001 --gid solvezilla --home /nonexistent --shell /usr/sbin/nologin solvezilla

WORKDIR /app

# Install official SolveZilla + open-source SolveZilla Checker wheels (zero other deps)
ARG SOLVEZILLA_VERSION=1.0.23
RUN pip install --only-binary=:all: \
    "solvezilla==${SOLVEZILLA_VERSION}" \
    "solvezilla-checker==${SOLVEZILLA_VERSION}"

COPY solvezilla_mcp ./solvezilla_mcp

USER solvezilla
EXPOSE 8724

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8724/healthz', timeout=3)"

CMD ["python3", "-m", "solvezilla_mcp.server"]
