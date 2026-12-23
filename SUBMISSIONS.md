# Directory Submission Playbook (Claude, OpenAI, Google, Official MCP Registry)

Everything needed to submit **`https://mcp.solvezilla.com`** across all major AI ecosystems once DNS + HTTPS are live.

## Canonical Listing Metadata (Reuse Across All 3 Platforms)
- **App / Connector Name:** `SolveZilla`
- **Tagline (short):** Exact-certified LP, MIP, and Convex QP optimization solver.
- **Description:** Solve scheduling, routing, portfolio, resource allocation, and linear/integer/quadratic optimization problems with SolveZilla, backed by exact rational verification via open-source Apache-2.0 `solvezilla-checker`. Free hosted sandbox supports up to 2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, and 10 seconds per solve with zero data retention. Need larger models, multi-threading, or private offline solves? Download SolveZilla locally (`pip install solvezilla`) at `solvezilla.com/#get-started` or upgrade to Pro ($99/mo, $0 Academic) at `solvezilla.com/#pricing`.
- **Remote MCP Endpoint (Streamable HTTP):** `https://mcp.solvezilla.com/mcp`
- **OpenAPI 3.1 Schema:** `https://mcp.solvezilla.com/openapi.json`
- **Homepage:** `https://solvezilla.com/`
- **Privacy Policy:** `https://solvezilla.com/privacy/` (also redirected from `https://mcp.solvezilla.com/privacy`)
- **Terms of Service:** `https://solvezilla.com/terms/` (also redirected from `https://mcp.solvezilla.com/terms`)
- **Icon:** `https://solvezilla.com/assets/apple-touch-icon.png`
- **Authentication:** None (stateless keyless Free tier; zero user data stored).

## Reviewer Test Prompts (Paste Into Every Portal)
1. **MIP Scheduling:** *"Use SolveZilla to cover 4 early shifts and 2 late shifts at minimum cost. An early-only shift costs $85, late-only $75, and a double shift covering both costs $140 (at most 2 doubles). Verify the optimal schedule."* (Expected: exact optimal cost **$450**, `early=2, late=0, both=2`, `proof_bundle_verified=true`.)
2. **Convex QP:** *"Use SolveZilla to minimize x^2 + y^2 - 2x - 4y subject to x + y = 2, x >= 0, y >= 0, and verify exact KKT optimality."* (Expected: exact optimal **-4.5** at `x=0.5, y=1.5`.)
3. **Solution Audit:** *"Check whether x=1, y=1 is feasible for 2x + y >= 5 with x, y >= 0 using verify_model_solution."* (Expected: `feasible=false` with exact violation report.)

---

## 1. Anthropic — Claude Connectors Directory
1. Go to **`https://claude.ai/directory/manage`** (signed in with a paid Pro/Max/Team/Enterprise account).
2. Click **Add Connector / Submit Remote MCP Server**.
3. Enter `https://mcp.solvezilla.com/mcp`, Authentication = **None**, and paste the Canonical Metadata + Reviewer Test Prompts above.
4. All 5 tools declare mandatory MCP `annotations` (`title`, `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, `openWorldHint: false`) for automated scanner compliance.

## 2. OpenAI — ChatGPT Apps Directory & Custom GPT
1. Complete individual/business identity verification in **`https://platform.openai.com/`** → **Apps**.
2. Copy the domain verification token OpenAI generates for `mcp.solvezilla.com`, set `OPENAI_APPS_CHALLENGE_TOKEN=<token>` on the droplet (in `docker-compose.yml` env or systemd drop-in), restart, and verify:
   ```sh
   curl -fsS https://mcp.solvezilla.com/.well-known/openai-apps-challenge
   ```
3. Upload the App package pointing to `https://mcp.solvezilla.com/mcp` with the Canonical Metadata & Reviewer Prompts.
4. **Immediate Custom GPT (live in 2 minutes, no directory wait):** In ChatGPT → **Explore GPTs → Create → Configure → Actions → Import from URL**, paste `https://mcp.solvezilla.com/openapi.json`, set Authentication = **None**, Privacy Policy = `https://solvezilla.com/privacy/`, and publish to the GPT Store.

## 3. Google — Gemini CLI Extensions Gallery & Connected Console
- **Gemini CLI / Antigravity Gallery (auto-indexed, zero form!):**
  1. `https://github.com/solvezilla/solvezilla-mcp` is **Public** on GitHub.
  2. Repository topic **`gemini-cli-extension`** is set (root `gemini-extension.json` + `GEMINI.md` are already in place).
- **Gemini Enterprise / Google Connected Console:**
  1. Request developer access in Google Connected Console.
  2. Register `https://mcp.solvezilla.com/mcp` (Streamable HTTP, Let's Encrypt CA TLS) and submit for review.

## 4. Official MCP Registry (`registry.modelcontextprotocol.io`)
Once live on HTTPS, publish `server.json` via `mcp-publisher` so Cursor, Windsurf, VS Code, and other catalogs auto-discover `com.solvezilla/solvezilla-mcp`.
