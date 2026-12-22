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
        "upgrade_options": {
            "self_hosted_pro": {
                "price": "$99/mo or $999/yr per workstation or worker",
                "limits": "Unlimited variables, constraints, nonzeros, and CPU threads — 100% private on your own hardware",
                "install": "pip install --only-binary=:all: solvezilla",
                "url": "https://license.solvezilla.com/account",
            },
            "academic": {
                "price": "$0 for verified students and faculty",
                "url": "https://license.solvezilla.com/academic",
            },
            "hosted_cloud_pro": {
                "summary": "Need multi-threaded or large-scale cloud solves via MCP/API?",
                "url": "https://solvezilla.com/licensing/",
            },
        },
    }


TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "name": "solve_mip",
        "description": (
            "Solve a Linear Program (LP) or Mixed-Integer Linear Program (MIP) with SolveZilla "
            "and verify the optimum in exact rational arithmetic. Hosted Free tier supports up to "
            "2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, and 10 seconds."
        ),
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
            "subject to linear constraints) with exact rational KKT verification (Free cap: 2,000 vars, 10 s)."
        ),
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
            "Solve a raw CPLEX .lp or .mps optimization model string with SolveZilla and return "
            "exact-verified optimal status, objective, bound, and variable assignments."
        ),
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
        "description": "Return SolveZilla hosted Free-tier limits, self-hosted local pricing ($99/mo Pro, $0 Academic), and Cloud Pro upgrade links.",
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
            "error": "Hosted Free solver queue is momentarily full. Retry in a few seconds, or run SolveZilla locally with zero wait (`pip install solvezilla`).",
            "upgrade_url": "https://solvezilla.com/#install",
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
            "error": "Hosted Free solve exceeded the 10-second wall-clock limit. Install SolveZilla locally (`pip install solvezilla`) or upgrade to Pro for longer multi-threaded solves.",
            "upgrade_url": "https://license.solvezilla.com/account",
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
<title>SolveZilla MCP &amp; Free Optimization API</title>
<style>
body{{font-family:Inter,system-ui,-apple-system,sans-serif;background:#07080B;color:#F3F5F8;max-width:820px;margin:48px auto;padding:0 20px;line-height:1.6}}
h1,h2{{letter-spacing:-.03em}} .accent{{color:#FF6A3D}} a{{color:#45C1FF}}
pre{{background:#11141B;border:1px solid rgba(255,255,255,.12);border-radius:12px;padding:14px 16px;overflow-x:auto;font-size:.88rem}}
.card{{background:#0C0E13;border:1px solid rgba(255,255,255,.1);border-radius:14px;padding:18px 20px;margin:18px 0}}
</style>
</head>
<body>
<h1>SolveZilla <span class="accent">MCP &amp; Free API</span></h1>
<p>Connect <strong>Claude</strong>, <strong>ChatGPT</strong>, or <strong>Gemini / Antigravity</strong> to an exact-certified LP, MIP, and Convex QP solver — zero install, zero model retention.</p>
<div class="card">
<h2>Endpoints</h2>
<ul>
  <li><strong>Remote MCP (Streamable HTTP JSON-RPC 2.0):</strong> <code>{PUBLIC_URL}/mcp</code></li>
  <li><strong>OpenAPI 3.1 Schema (ChatGPT Actions / Gemini Tools):</strong> <a href="/openapi.json"><code>{PUBLIC_URL}/openapi.json</code></a></li>
  <li><strong>Limits &amp; Pricing:</strong> <a href="/v1/limits"><code>{PUBLIC_URL}/v1/limits</code></a> · <strong>Health:</strong> <a href="/healthz"><code>/healthz</code></a></li>
</ul>
</div>
<div class="card">
<h2>Free Hosted Caps &amp; Scaling Up</h2>
<p>Free hosted solves cover up to <strong>2,000 variables, 2,000 constraints, 40,000 nonzeros, 1 thread, 10 seconds</strong> with exact rational verification via Apache-2.0 <code>solvezilla-checker</code>.</p>
<p>Need larger models, multi-threading, or 100% private offline runs? Run locally on your own hardware (<code>pip install solvezilla</code>, $99/mo Pro or $0 Academic) or manage worker licenses at <a href="https://license.solvezilla.com/account">license.solvezilla.com</a>.</p>
</div>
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
                    "Use SolveZilla tools to solve LP, MIP, and Convex QP models with exact rational verification. "
                    "If a solve hits a hosted Free-tier limit, present both the self-hosted (`pip install solvezilla`, "
                    "$99/mo Pro or $0 Academic) and hosted Cloud Pro options clearly to the user."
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

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept, Mcp-Session-Id, Authorization")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, obj: Any) -> None:
        self._send_bytes(status, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

    def _read_json_body(self) -> tuple[Any | None, str | None]:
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

    def do_GET(self) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        if path == "/":
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", LANDING_HTML.encode("utf-8"))
        elif path == "/healthz":
            self._send_json(HTTPStatus.OK, {"ok": True, "service": SERVER_NAME, "version": __version__})
        elif path == "/openapi.json":
            self._send_json(HTTPStatus.OK, _openapi_spec())
        elif path == "/v1/limits":
            self._send_json(HTTPStatus.OK, _pricing_and_limits_payload())
        elif path == "/mcp":
            self._send_json(
                HTTPStatus.OK,
                {
                    "service": SERVER_NAME,
                    "protocol": "MCP Streamable HTTP (JSON-RPC 2.0 via POST /mcp)",
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "openapi": f"{PUBLIC_URL}/openapi.json",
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
                    "error": f"Free hosted rate limit ({RATE_LIMIT_RPM} requests/min) exceeded. Run locally with zero rate limits (`pip install solvezilla`).",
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
