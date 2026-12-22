# SolveZilla Hosted Free MCP & OpenAPI Server (`mcp.solvezilla.com`)

A lightweight, zero-framework, sandboxed **Remote MCP (Streamable HTTP JSON-RPC 2.0)** and **OpenAPI 3.1** service letting **Claude**, **ChatGPT**, and **Google Gemini / Antigravity** users test **SolveZilla Free** directly in chat with independent exact rational verification (`solvezilla-checker`).

## Security & Isolation Design
- **Zero arbitrary code execution:** Accepts only declarative JSON LP/MIP/QP schemas and raw `.lp`/`.mps` text (max 256 KiB).
- **Ephemeral scrubbed worker subprocess per solve:** Every solve runs under `SOLVEZILLA_LICENSE_FILE=NONE`, `SOLVEZILLA_LEASE_FILE=NONE`, `TALUSBOUND_LICENSE_FILE=NONE`, `TALUSBOUND_LEASE_FILE=NONE`, `HOME=/nonexistent`, hard `RLIMIT_CPU` / `RLIMIT_AS` / `RLIMIT_FSIZE`, and a 14 s kill timer.
- **Zero shared state with `license.solvezilla.com` or co-hosted apps:** Container runs read-only, non-root (`uid 10001`), `cap_drop: ALL`, `no-new-privileges`, capped at `1.5` vCPUs, `1.5 GiB` RAM, `64` PIDs, `2` concurrent solves, and `30 req/min` per IP.
- **Zero model retention:** All models are solved in memory / ephemeral tmpfs and discarded immediately.

## Connecting AI Clients

### 1. Claude (Claude.ai Connectors / Claude Desktop / Claude Code)
Add Remote MCP URL: `https://mcp.solvezilla.com/mcp`

### 2. ChatGPT (Custom GPT Actions or Remote MCP)
- **Custom GPT Action:** Import OpenAPI schema from `https://mcp.solvezilla.com/openapi.json` (Authentication: None).
- **Remote MCP Connector:** Point at `https://mcp.solvezilla.com/mcp`.

### 3. Google Gemini / Antigravity
Add to your MCP config:
```json
{
  "mcpServers": {
    "solvezilla": {
      "serverUrl": "https://mcp.solvezilla.com/mcp"
    }
  }
}
```

## Deploy on a Droplet (Docker + Apache2 TLS)
```sh
# 1. Point DNS A record for mcp.solvezilla.com -> droplet IP, obtain cert:
sudo certbot certonly --apache -d mcp.solvezilla.com

# 2. Launch isolated container bound strictly to 127.0.0.1:8724:
docker compose up -d --build

# 3. Enable Apache2 reverse proxy:
sudo cp deploy/mcp.solvezilla.com.conf /etc/apache2/sites-available/
sudo a2ensite mcp.solvezilla.com && sudo apache2ctl configtest && sudo systemctl reload apache2
```
