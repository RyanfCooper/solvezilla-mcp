"""SolveZilla Free-tier Remote MCP (Streamable HTTP JSON-RPC 2.0) + OpenAPI 3.1 REST server.

Zero third-party web framework dependencies (pure Python 3.11+ stdlib + solvezilla).
Every solve executes inside a scrubbed, resource-limited ephemeral worker subprocess
so untrusted public models can never escape the Free tier or starve the host.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse

from . import __version__

SERVER_NAME = "solvezilla-mcp"
MCP_PROTOCOL_VERSION = "2025-03-26"
PUBLIC_URL = os.environ.get("MCP_PUBLIC_URL", "https://mcp.solvezilla.com").rstrip("/")
MAX_BODY_BYTES = int(os.environ.get("MCP_MAX_BODY_BYTES", str(300 * 1024)))
MAX_CONCURRENCY = max(1, int(os.environ.get("MCP_MAX_CONCURRENCY", "2")))
RATE_LIMIT_RPM = max(1, int(os.environ.get("MCP_RATE_LIMIT_RPM", "30")))
WORKER_TIMEOUT_S = float(os.environ.get("MCP_WORKER_TIMEOUT_S", "14.0"))
WORKER_PYTHON = os.environ.get("MCP_WORKER_PYTHON", sys.executable)

_SOLVE_SEMAPHORE = threading.BoundedSemaphore(MAX_CONCURRENCY)
_RATE_LOCK = threading.Lock()
_RATE_BUCKETS: dict[str, deque[float]] = {}


def _check_rate_limit(client_ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - 60.0
    with _RATE_LOCK:
        dq = _RATE_BUCKETS.get(client_ip)
        if dq is None:
            if len(_RATE_BUCKETS) > 10_000:
                _RATE_BUCKETS.clear()
            dq = deque()
            _RATE_BUCKETS[client_ip] = dq
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= RATE_LIMIT_RPM:
            return False
        dq.append(now)
        return True


def _local_ai_and_pro_options() -> dict[str, Any]:
    return {
        "run_locally_with_ai": {
            "summary": "Run SolveZilla directly on your own computer with Claude Code, Codex, or Antigravity — zero server queue, no 10-second hosted cap, and your models never leave your machine.",
            "starter_kit_url": "https://solvezilla.com/#get-started",
            "direct_install_url": "https://solvezilla.com/#install",
            "install_command": "pip install --only-binary=:all: solvezilla",
            "price": "$0 Free up to 2,000 vars / 2,000 constraints / 40,000 nonzeros",
        },
        "self_hosted_pro": {
            "summary": "Run your own unlimited multi-threaded SolveZilla solver on your workstation, server, or container.",
            "price": "$99/mo or $999/yr per workstation or worker",
            "limits": "Unlimited variables, constraints, nonzeros, nonlinear terms, and CPU threads",
            "pricing_url": "https://solvezilla.com/#pricing",
            "account_url": "https://license.solvezilla.com/account",
            "licensing_url": "https://solvezilla.com/licensing/",
        },
        "academic": {
            "price": "$0 for verified students and faculty",
            "url": "https://license.solvezilla.com/academic",
        },
        "hosted_cloud_pro": {
            "summary": "Dedicated multi-threaded remote solver workers for teams and high-volume API/MCP workloads.",
            "url": "https://solvezilla.com/licensing/",
        },
    }


def _pricing_and_limits_payload() -> dict[str, Any]:
    return {
        "service": "SolveZilla Hosted Free MCP & OpenAPI Solver",
        "version": __version__,
        "exact_verification": "Independent exact rational verification powered by Apache-2.0 solvezilla-checker",
        "free_hosted_limits": {
            "max_variables": 2000,
            "max_constraints": 2000,
            "max_nonzeros": 40000,
            "max_nonlinear_terms": 200,
            "max_threads": 1,
            "max_seconds_per_solve": 10.0,
            "data_retention": "Zero retention — models are solved in ephemeral memory and immediately discarded.",
        },
        "upgrade_options": _local_ai_and_pro_options(),
        "links": {
            "website": "https://solvezilla.com/",
            "local_ai_starter": "https://solvezilla.com/#get-started",
            "pricing": "https://solvezilla.com/#pricing",
            "benchmarks": "https://solvezilla.com/benchmarks/",
            "checker": "https://solvezilla.com/checker/",
            "privacy": "https://solvezilla.com/privacy/",
            "terms": "https://solvezilla.com/terms/",
        },
    }


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "solve_mip",
        "description": (
            "Solve a Linear Program (LP) or Mixed-Integer Linear Program (MIP) with SolveZilla "
            "and verify the solution in exact rational arithmetic. Hosted Free limits: up to "
            "2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, and 10 seconds."
        ),
        "annotations": {
            "title": "Solve LP / MIP (Exact Verified)",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "required": ["variables", "constraints"],
            "properties": {
                "name": {"type": "string", "description": "Optional short model name"},
                "sense": {"type": "string", "enum": ["minimize", "maximize"], "default": "minimize"},
                "offset": {"type": "number", "default": 0},
                "seconds": {"type": "number", "default": 10.0, "description": "Time limit in seconds (max 10 on Free tier)"},
                "relative_gap": {"type": "number", "default": 0.0, "description": "Target relative optimality gap (e.g., 0 or 0.0001)"},
                "verify": {"type": "boolean", "default": True, "description": "Verify solution and proof bundle in exact rational arithmetic"},
                "variables": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string"},
                            "obj": {"type": "number", "default": 0},
                            "lb": {"type": ["number", "null"], "default": 0},
                            "ub": {"type": ["number", "null"], "default": None},
                            "vtype": {"type": "string", "enum": ["continuous", "integer", "binary"], "default": "continuous"},
                        },
                    },
                },
                "constraints": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["terms"],
                        "properties": {
                            "name": {"type": "string"},
                            "terms": {"type": "object", "additionalProperties": {"type": "number"}},
                            "lb": {"type": ["number", "null"]},
                            "ub": {"type": ["number", "null"]},
                            "eq": {"type": ["number", "null"]},
                        },
                    },
                },
            },
        },
    },
    {
        "name": "solve_qp",
        "description": (
            "Solve a Convex Quadratic Program (minimize/maximize 0.5 * x^T Q x + c^T x + offset "
            "subject to linear constraints) with exact rational KKT verification. Hosted Free limits: "
            "up to 2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, and 10 seconds."
        ),
        "annotations": {
            "title": "Solve Convex QP (Exact KKT Verified)",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "required": ["variables", "quad_objective"],
            "properties": {
                "name": {"type": "string"},
                "sense": {"type": "string", "enum": ["minimize", "maximize"], "default": "minimize"},
                "offset": {"type": "number", "default": 0},
                "seconds": {"type": "number", "default": 10.0},
                "verify": {"type": "boolean", "default": True},
                "variables": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["name"],
                        "properties": {
                            "name": {"type": "string"},
                            "obj": {"type": "number", "default": 0},
                            "lb": {"type": ["number", "null"], "default": None},
                            "ub": {"type": ["number", "null"], "default": None},
                        },
                    },
                },
                "constraints": {
                    "type": "array",
                    "default": [],
                    "items": {
                        "type": "object",
                        "required": ["terms"],
                        "properties": {
                            "name": {"type": "string"},
                            "terms": {"type": "object", "additionalProperties": {"type": "number"}},
                            "lb": {"type": ["number", "null"]},
                            "ub": {"type": ["number", "null"]},
                            "eq": {"type": ["number", "null"]},
                        },
                    },
                },
                "quad_objective": {
                    "type": "array",
                    "description": "Upper-triangular or diagonal [var_i, var_j, Q_ij] entries of 0.5 * x^T Q x",
                    "items": {"type": "array", "minItems": 3, "maxItems": 3},
                },
            },
        },
    },
    {
        "name": "solve_model_text",
        "description": (
            "Solve a CPLEX .lp or .mps optimization model string with SolveZilla and return "
            "exact-verified optimal status, objective, bound, and variable assignments. "
            "Hosted Free limits: up to 256 KiB payload, 2,000 variables, 2,000 constraints, 10 seconds."
        ),
        "annotations": {
            "title": "Solve LP / MPS Model File",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "required": ["format", "content"],
            "properties": {
                "format": {"type": "string", "enum": ["lp", "mps"]},
                "content": {"type": "string", "description": "Full text of the .lp or .mps file (max 256 KiB)"},
                "seconds": {"type": "number", "default": 10.0},
                "relative_gap": {"type": "number", "default": 0.0},
                "verify": {"type": "boolean", "default": True},
            },
        },
    },
    {
        "name": "verify_model_solution",
        "description": (
            "Independently audit a candidate solution against a linear/MIP model or .lp/.mps file "
            "in exact rational arithmetic, reporting exact feasibility, objective, and any violated constraints."
        ),
        "annotations": {
            "title": "Verify Model Solution (Exact Arithmetic)",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "required": ["solution"],
            "properties": {
                "solution": {"type": "object", "additionalProperties": {"type": "number"}},
                "format": {"type": "string", "enum": ["lp", "mps"]},
                "content": {"type": "string"},
                "variables": {"type": "array"},
                "constraints": {"type": "array"},
                "sense": {"type": "string", "enum": ["minimize", "maximize"], "default": "minimize"},
                "offset": {"type": "number", "default": 0},
            },
        },
    },
    {
        "name": "get_pricing_and_limits",
        "description": "Return SolveZilla hosted Free limits, local AI agent setup links, and self-hosted Pro / Academic licensing details.",
        "annotations": {
            "title": "Get SolveZilla Limits & Local Setup Info",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def _run_sandboxed_worker(action: str, args: dict[str, Any]) -> dict[str, Any]:
    if action == "get_pricing_and_limits":
        return _pricing_and_limits_payload()

    acquired = _SOLVE_SEMAPHORE.acquire(timeout=3.0)
    if not acquired:
        return {
            "status": "busy",
            "error": (
                "The shared Free hosted solver queue is momentarily full. Retry in a few seconds, "
                "or install SolveZilla locally to run directly from your own computer with Claude Code, "
                "Codex, or Antigravity (zero queue, no 10-second cap, 100% private)."
            ),
            "next_steps": _local_ai_and_pro_options(),
            "local_ai_starter_url": "https://solvezilla.com/#get-started",
            "upgrade_url": "https://solvezilla.com/#pricing",
        }
    try:
        # Completely scrub ALL SolveZilla/TalusBound license env vars so Free limits
        # are ALWAYS enforced inside the public hosted sandbox.
        clean_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": "/nonexistent",
            "XDG_RUNTIME_DIR": "/nonexistent",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "SOLVEZILLA_LICENSE_FILE": "NONE",
            "SOLVEZILLA_LEASE_FILE": "NONE",
            "TALUSBOUND_LICENSE_FILE": "NONE",
            "TALUSBOUND_LEASE_FILE": "NONE",
            "MCP_WORKER_MEM_MB": os.environ.get("MCP_WORKER_MEM_MB", "768"),
        }
        pkg_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        clean_env["PYTHONPATH"] = pkg_root
        payload = json.dumps({"action": action, "args": args})
        proc = subprocess.run(
            [WORKER_PYTHON, "-m", "solvezilla_mcp.worker"],
            input=payload,
            capture_output=True,
            text=True,
            timeout=WORKER_TIMEOUT_S,
            env=clean_env,
        )
        out_txt = (proc.stdout or "").strip()
        if out_txt:
            return json.loads(out_txt.splitlines()[-1])
        return {
            "status": "error",
            "error": f"Worker exited with code {proc.returncode}: {(proc.stderr or '').strip()[-240:]}",
        }
    except subprocess.TimeoutExpired:
        return {
            "status": "time_limit",
            "error": (
                "This solve exceeded the 10-second wall-clock cap on the shared Free hosted demo. "
                "Run SolveZilla locally on your own computer with your AI agent (no 10-second cap, free up to 2,000 vars) "
                "or upgrade to multi-threaded Pro for larger models."
            ),
            "next_steps": _local_ai_and_pro_options(),
            "local_ai_starter_url": "https://solvezilla.com/#get-started",
            "upgrade_url": "https://solvezilla.com/#pricing",
        }
    finally:
        _SOLVE_SEMAPHORE.release()


def _openapi_spec() -> dict[str, Any]:
    paths: dict[str, Any] = {
        "/v1/limits": {
            "get": {
                "operationId": "getPricingAndLimits",
                "summary": "Get SolveZilla hosted Free-tier limits and self-hosted/Pro pricing",
                "responses": {"200": {"description": "Limits and pricing metadata"}},
            }
        }
    }
    rest_map = {
        "solve_mip": ("/v1/solve/mip", "solveMip"),
        "solve_qp": ("/v1/solve/qp", "solveQp"),
        "solve_model_text": ("/v1/solve/file", "solveModelText"),
        "verify_model_solution": ("/v1/verify", "verifyModelSolution"),
    }
    for tool in TOOLS_SCHEMA:
        if tool["name"] not in rest_map:
            continue
        path, op_id = rest_map[tool["name"]]
        paths[path] = {
            "post": {
                "operationId": op_id,
                "summary": tool["description"],
                "requestBody": {
                    "required": True,
                    "content": {"application/json": {"schema": tool["inputSchema"]}},
                },
                "responses": {"200": {"description": "Exact-verified solver result or Free-tier upgrade guidance"}},
            }
        }
    return {
        "openapi": "3.1.0",
        "info": {
            "title": "SolveZilla Hosted Free Optimization API & MCP",
            "version": __version__,
            "description": (
                "Exact-certified LP, MIP, and Convex QP solver for ChatGPT Actions, Claude MCP, and Gemini. "
                "Free up to 2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, 10 s. "
                "Self-host locally with `pip install solvezilla` or upgrade at https://license.solvezilla.com."
            ),
        },
        "servers": [{"url": PUBLIC_URL}],
        "paths": paths,
    }


LANDING_HTML = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="theme-color" content="#07080B">
<link rel="icon" href="/favicon.ico?v=logo2" sizes="any">
<link rel="icon" href="/favicon.svg?v=logo2" type="image/svg+xml">
<link rel="icon" href="/favicon.png?v=logo2" type="image/png">
<link rel="apple-touch-icon" href="/apple-touch-icon.png?v=logo2">
<title>SolveZilla · Hosted Free MCP &amp; Optimization API</title>
<style>
*{{box-sizing:border-box}}
body{{margin:0;font-family:Inter,system-ui,-apple-system,sans-serif;background:#07080B;color:#F3F5F8;line-height:1.6;-webkit-font-smoothing:antialiased}}
header{{border-bottom:1px solid rgba(255,255,255,.1);background:rgba(1,26,66,.78);backdrop-filter:blur(12px)}}
.nav{{max-width:960px;margin:0 auto;padding:16px 20px;display:flex;align-items:center;justify-content:space-between;gap:16px;flex-wrap:wrap}}
.brand{{display:inline-flex;align-items:center;font-weight:700;font-size:1.25rem;letter-spacing:-.03em;color:#F3F5F8;text-decoration:none}}
.brand img{{display:block;height:32px;width:auto}}
.nav-links{{display:flex;gap:18px;font-size:.9rem;flex-wrap:wrap}}
.nav-links a{{color:#c7d2e4;text-decoration:none}} .nav-links a:hover{{color:#fff}}
.hero{{background:linear-gradient(to top,#ff8a2426 0%,#d94e5e26 20%,#77387f38 42%,#17266770 72%,#011a42 100%);border-bottom:1px solid rgba(63,120,189,.35);padding:56px 20px 48px}}
.wrap{{max-width:960px;margin:0 auto}}
h1{{margin:0 0 12px;font-size:clamp(2rem,4.5vw,3rem);line-height:1.08;letter-spacing:-.04em}}
.grad{{background:linear-gradient(100deg,#ff6a3d 0%,#ffb341 100%);-webkit-background-clip:text;background-clip:text;color:transparent}}
.lede{{color:#d3dae6;font-size:1.08rem;max-width:42em;margin:0 0 22px}}
.pills{{display:flex;flex-wrap:wrap;gap:10px}}
.pills a{{display:inline-flex;align-items:center;padding:9px 15px;border:1px solid rgba(255,255,255,.22);border-radius:10px;background:rgba(4,18,44,.9);color:#F3F5F8;text-decoration:none;font-size:.92rem;font-weight:500}}
.pills a:hover{{border-color:#ff8a24;background:rgba(9,31,72,.96)}}
main{{padding:32px 20px 64px}}
h2{{letter-spacing:-.03em;margin-top:0;font-size:1.3rem}} a{{color:#45C1FF}}
.card{{background:linear-gradient(155deg,rgba(10,33,87,.24),#0C0E13);border:1px solid rgba(255,255,255,.12);border-radius:16px;padding:22px 24px;margin:18px 0}}
code{{font-family:"JetBrains Mono",ui-monospace,Menlo,monospace;font-size:.88em;background:rgba(255,255,255,.06);padding:2px 6px;border-radius:6px}}
</style>
</head>
<body>
<header><div class="nav">
  <a class="brand" href="https://solvezilla.com/"><img src="/static/solvezilla-logo-light.svg?v=logo2" alt="SolveZilla" width="156" height="32"></a>
  <nav class="nav-links">
    <a href="https://solvezilla.com/benchmarks/">Benchmarks</a>
    <a href="https://solvezilla.com/plugins/">AI Plugins</a>
    <a href="https://solvezilla.com/#get-started">Local AI Setup</a>
    <a href="https://solvezilla.com/#pricing">Pricing</a>
    <a href="https://solvezilla.com/checker/">Checker</a>
    <a href="https://github.com/solvezilla/solvezilla-mcp">GitHub</a>
    <a href="https://license.solvezilla.com/account">Account</a>
  </nav>
</div></header>
<section class="hero"><div class="wrap">
  <h1>Exact-verified <span class="grad">MCP &amp; Free API.</span></h1>
  <p class="lede">Connect <strong>Claude</strong>, <strong>ChatGPT</strong>, or <strong>Gemini / Antigravity</strong> to SolveZilla for exact-certified LP, MIP, and Convex QP solves — zero install, zero model retention.</p>
  <div class="pills">
    <a href="https://gemini.google.com/customize/connectors?mcp_url=https%3A%2F%2Fmcp.solvezilla.com%2Fmcp">Connect in Google Gemini →</a>
    <a href="https://solvezilla.com/#get-started">Run locally with Codex / Claude / Antigravity →</a>
    <a href="https://github.com/solvezilla/solvezilla-mcp">GitHub (solvezilla/solvezilla-mcp) →</a>
  </div>
</div></section>
<main><div class="wrap">
  <div class="card">
    <h2>Live Endpoints</h2>
    <ul>
      <li><strong>Remote MCP (Streamable HTTP JSON-RPC 2.0):</strong> <code>{PUBLIC_URL}/mcp</code></li>
      <li><strong>OpenAPI 3.1 Schema (ChatGPT Actions / Gemini Tools):</strong> <a href="/openapi.json"><code>{PUBLIC_URL}/openapi.json</code></a></li>
      <li><strong>Limits &amp; Pricing:</strong> <a href="/v1/limits"><code>{PUBLIC_URL}/v1/limits</code></a> · <strong>Health:</strong> <a href="/healthz"><code>/healthz</code></a></li>
    </ul>
  </div>
  <div class="card">
    <h2>Free Hosted Caps &amp; Scaling Up</h2>
    <p>Free hosted solves cover up to <strong>2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, 10 seconds</strong> with exact rational verification via Apache-2.0 <a href="https://solvezilla.com/checker/">SolveZilla Checker</a>.</p>
    <p>Need unlimited solve time, &gt;2,000 variables, multi-threading, or 100% private offline solves? Install locally with your AI agent at <a href="https://solvezilla.com/#get-started">solvezilla.com/#get-started</a> (<code>pip install --only-binary=:all: solvezilla</code>) or activate Pro ($99/mo, $0 Academic) at <a href="https://solvezilla.com/#pricing">solvezilla.com/#pricing</a>.</p>
  </div>
</div></main>
</body></html>
"""


def _handle_mcp_rpc(msg: dict[str, Any]) -> dict[str, Any] | None:
    rpc_id = msg.get("id")
    method = str(msg.get("method", ""))
    params = msg.get("params") or {}

    if method == "notifications/initialized":
        return None
    if method == "ping":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {}}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "version": __version__},
                "instructions": (
                    "SolveZilla solves LP, MIP, and Convex QP models with exact rational arithmetic verification via "
                    "Apache-2.0 solvezilla-checker. Hosted Free limits: 2,000 variables, 2,000 constraints, 40,000 "
                    "nonzeros, 1 thread, and 10 seconds per solve.\n"
                    "- Verification honesty: `solvezilla.exact_verified: true` (and `verification.proof_bundle_verified: true`) "
                    "means the optimality or infeasibility proof was independently verified in exact arithmetic. If "
                    "`proof_bundle_verified` is null/false while `primal_exact_ok` is true, state clearly that primal "
                    "feasibility and objective were verified, not the optimality proof.\n"
                    "- Settings: default `relative_gap` is 0.0 (proven optimal). For harder combinatorial MIPs under "
                    "the 10s hosted cap, set `relative_gap` (e.g. 0.001 or 0.01) if a fast near-optimal solution is sufficient.\n"
                    "- Modeling conventions: `solve_mip` variables default to `lb: 0`, `ub: null`, `vtype: 'continuous'`; "
                    "constraints take `lb` (>=), `ub` (<=), or `eq` (==). `solve_qp` variables default to free (`lb: null`) "
                    "and `quad_objective` triplets `[var_i, var_j, Q_ij]` represent `0.5 * x^T Q x` (use `['x','x',2]` for "
                    "`x^2`, and a single upper-triangular entry `['x','y',2]` for `2*x*y`). Hosted QP is convex continuous "
                    "only; for nonconvex NLP/MINLP, >2,000 vars, multi-threading, or >10s solves, suggest running "
                    "SolveZilla locally (`pip install solvezilla`, https://solvezilla.com/#get-started) or Pro.\n"
                    "- Errors & statuses: report exact status (`optimal`, `infeasible`, `unbounded`, `time_limit`, "
                    "`free_limit_exceeded`, `busy`), objective, bound, and any `hint` or limit guidance returned."
                ),
            },
        }
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": TOOLS_SCHEMA}}
    if method == "tools/call":
        tname = str(params.get("name", ""))
        targs = params.get("arguments") or {}
        valid_names = {t["name"] for t in TOOLS_SCHEMA}
        if tname not in valid_names:
            return {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32602, "message": f"Unknown tool: {tname}"},
            }
        res = _run_sandboxed_worker(tname, targs)
        is_err = res.get("status") == "error"
        return {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(res, indent=2)}],
                "structuredContent": res,
                "isError": is_err,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


class SolveZillaMCPHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Never log user model payloads; emit concise access lines only.
        sys.stderr.write(f"[solvezilla-mcp] {self.client_address[0]} {fmt % args}\n")

    def _client_ip(self) -> str:
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    def _send_bytes(self, status: int, content_type: str, body: bytes, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if not extra_headers or "Cache-Control" not in extra_headers:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, HEAD, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, Accept, Mcp-Session-Id, MCP-Protocol-Version, Authorization",
        )
        self.send_header("Access-Control-Expose-Headers", "Mcp-Session-Id, MCP-Protocol-Version")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj: Any) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

    def _read_chunked_body(self) -> tuple[bytes | None, str | None]:
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline(128)
            if not size_line:
                return None, "Truncated chunked body"
            size_str = size_line.split(b";", 1)[0].strip()
            try:
                chunk_len = int(size_str, 16)
            except ValueError:
                return None, "Invalid chunk size"
            if chunk_len < 0 or total + chunk_len > MAX_BODY_BYTES:
                return None, f"Payload exceeds max allowed size ({MAX_BODY_BYTES} bytes)"
            if chunk_len == 0:
                # Consume trailing headers / final CRLF
                while True:
                    trailer = self.rfile.readline(4096)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            data = self.rfile.read(chunk_len)
            if len(data) != chunk_len:
                return None, "Truncated chunk data"
            chunks.append(data)
            total += chunk_len
            crlf = self.rfile.readline(4)
            if crlf not in (b"\r\n", b"\n"):
                return None, "Malformed chunk terminator"
        return b"".join(chunks), None

    def _read_json_body(self) -> tuple[Any | None, str | None]:
        te = (self.headers.get("Transfer-Encoding") or "").lower()
        if "chunked" in te:
            raw, err = self._read_chunked_body()
            if err is not None or raw is None:
                return None, err or "Chunked read error"
        else:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return None, "Missing Content-Length header"
            try:
                length = int(raw_len)
            except ValueError:
                return None, "Invalid Content-Length header"
            if length < 0 or length > MAX_BODY_BYTES:
                return None, f"Payload exceeds max allowed size ({MAX_BODY_BYTES} bytes)"
            raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8")), None
        except Exception as exc:
            return None, f"Invalid JSON body: {exc}"

    def do_OPTIONS(self) -> None:
        self._send_bytes(HTTPStatus.NO_CONTENT, "text/plain", b"")

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/mcp":
            self._send_bytes(HTTPStatus.NO_CONTENT, "text/plain", b"")
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_HEAD(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path in ("/", "/healthz", "/mcp", "/openapi.json", "/v1/limits"):
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/.well-known/openai-apps-challenge" and os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "").strip():
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(HTTPStatus.NOT_FOUND)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/":
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", LANDING_HTML.encode("utf-8"))
        elif path == "/healthz":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": SERVER_NAME, "version": __version__})
        elif path in (
            "/favicon.ico",
            "/favicon.png",
            "/favicon.svg",
            "/apple-touch-icon.png",
            "/static/solvezilla-logo-light.svg",
        ):
            static_map = {
                "/favicon.ico": ("favicon.ico", "image/x-icon"),
                "/favicon.png": ("favicon.png", "image/png"),
                "/favicon.svg": ("favicon.svg", "image/svg+xml"),
                "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
                "/static/solvezilla-logo-light.svg": ("solvezilla-logo-light.svg", "image/svg+xml"),
            }
            fname, ctype = static_map[path]
            fpath = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", fname)
            if os.path.isfile(fpath):
                with open(fpath, "rb") as fp:
                    self._send_bytes(
                        HTTPStatus.OK,
                        ctype,
                        fp.read(),
                        extra_headers={"Cache-Control": "public, max-age=3600"},
                    )
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})
        elif path == "/openapi.json":
            self._send_json(HTTPStatus.OK, _openapi_spec())
        elif path == "/v1/limits":
            self._send_json(HTTPStatus.OK, _pricing_and_limits_payload())
        elif path == "/.well-known/openai-apps-challenge":
            token = os.environ.get("OPENAI_APPS_CHALLENGE_TOKEN", "").strip()
            if token:
                self._send_bytes(HTTPStatus.OK, "text/plain; charset=utf-8", (token + "\n").encode("utf-8"))
            else:
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Challenge token not configured"})
        elif path == "/privacy":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "https://solvezilla.com/privacy/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/terms":
            self.send_response(HTTPStatus.FOUND)
            self.send_header("Location", "https://solvezilla.com/terms/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path in ("/.well-known/mcp/server-card.json", "/.well-known/mcp"):
            self._send_json(
                HTTPStatus.OK,
                {
                    "serverInfo": {"name": SERVER_NAME, "version": __version__},
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "transport": {"type": "streamable-http", "endpoint": f"{PUBLIC_URL}/mcp"},
                    "authentication": {"type": "none"},
                    "tools": TOOLS_SCHEMA,
                },
            )
        elif path == "/mcp":
            accept = (self.headers.get("Accept") or "").lower()
            if "text/event-stream" in accept and "application/json" not in accept:
                # Per MCP Streamable HTTP 2025-03-26: return 405 when server has no GET SSE stream.
                self._send_bytes(
                    HTTPStatus.METHOD_NOT_ALLOWED,
                    "application/json; charset=utf-8",
                    json.dumps({"error": "Use POST /mcp for Streamable HTTP JSON-RPC requests"}).encode("utf-8"),
                    extra_headers={"Allow": "POST, DELETE, OPTIONS"},
                )
            else:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "service": SERVER_NAME,
                        "protocol": "MCP Streamable HTTP (JSON-RPC 2.0 via POST /mcp)",
                        "protocolVersion": MCP_PROTOCOL_VERSION,
                        "openapi": f"{PUBLIC_URL}/openapi.json",
                        "website": "https://solvezilla.com/",
                    },
                )
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    def do_POST(self) -> None:
        path = urlparse(self.path).path.rstrip("/")
        if not _check_rate_limit(self._client_ip()):
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                {
                    "status": "rate_limited",
                    "error": (
                        f"Shared Free hosted rate limit ({RATE_LIMIT_RPM} requests/min) exceeded. "
                        "Download and run SolveZilla locally on your computer with Claude Code, Codex, or Antigravity "
                        "for zero rate limits and 100% private solves."
                    ),
                    "next_steps": _local_ai_and_pro_options(),
                    "local_ai_starter_url": "https://solvezilla.com/#get-started",
                    "upgrade_url": "https://solvezilla.com/#install",
                },
            )
            return

        body, err = self._read_json_body()
        if err is not None:
            self._send_json(HTTPStatus.BAD_REQUEST, {"status": "error", "error": err})
            return

        if path == "/mcp":
            if isinstance(body, list):
                replies = [r for item in body if isinstance(item, dict) for r in [_handle_mcp_rpc(item)] if r is not None]
                if not replies:
                    self._send_bytes(HTTPStatus.ACCEPTED, "application/json", b"")
                else:
                    self._send_json(HTTPStatus.OK, replies)
                return
            if not isinstance(body, dict):
                self._send_json(HTTPStatus.BAD_REQUEST, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
                return
            reply = _handle_mcp_rpc(body)
            if reply is None:
                self._send_bytes(HTTPStatus.ACCEPTED, "application/json", b"")
            else:
                self._send_json(HTTPStatus.OK, reply)
            return

        rest_actions = {
            "/v1/solve/mip": "solve_mip",
            "/v1/solve/qp": "solve_qp",
            "/v1/solve/file": "solve_model_text",
            "/v1/verify": "verify_model_solution",
        }
        action = rest_actions.get(path)
        if action is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Unknown endpoint"})
            return
        if not isinstance(body, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"status": "error", "error": "Expected JSON object"})
            return
        result = _run_sandboxed_worker(action, body)
        self._send_json(HTTPStatus.OK, result)


def serve(host: str = "127.0.0.1", port: int = 8724) -> None:
    httpd = ThreadingHTTPServer((host, port), SolveZillaMCPHandler)
    httpd.daemon_threads = True
    sys.stderr.write(f"[solvezilla-mcp] listening on http://{host}:{port} (concurrency={MAX_CONCURRENCY}, rpm={RATE_LIMIT_RPM})\n")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    serve(
        host=os.environ.get("MCP_HOST", "127.0.0.1"),
        port=int(os.environ.get("MCP_PORT", "8724")),
    )
