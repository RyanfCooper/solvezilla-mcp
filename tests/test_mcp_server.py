"""End-to-end tests for SolveZilla Free-tier Remote MCP & OpenAPI Server."""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from solvezilla_mcp.server import SolveZillaMCPHandler


@pytest.fixture(scope="module")
def live_server():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), SolveZillaMCPHandler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{port}"
    httpd.shutdown()
    httpd.server_close()


def _http_json(url: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"} if data is not None else {},
        method="POST" if data is not None else "GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8")
        return e.code, (json.loads(raw) if raw else {})


def test_discovery_and_openapi(live_server: str):
    code, health = _http_json(f"{live_server}/healthz")
    assert code == 200 and health["ok"] is True

    code, spec = _http_json(f"{live_server}/openapi.json")
    assert code == 200 and spec["openapi"] == "3.1.0"
    for p in ("/v1/solve/mip", "/v1/solve/qp", "/v1/solve/file", "/v1/verify", "/v1/limits"):
        assert p in spec["paths"]

    code, lim = _http_json(f"{live_server}/v1/limits")
    assert code == 200
    assert lim["free_hosted_limits"]["max_variables"] == 2000
    assert "$99/mo" in lim["upgrade_options"]["self_hosted_pro"]["price"]


def test_mcp_lifecycle_and_exact_mip_solve(live_server: str):
    code, init = _http_json(f"{live_server}/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    assert code == 200
    assert init["result"]["serverInfo"]["name"] == "solvezilla-mcp"

    code, _ = _http_json(f"{live_server}/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert code == 202

    code, tools_resp = _http_json(f"{live_server}/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert code == 200
    tools = tools_resp["result"]["tools"]
    names = {t["name"] for t in tools}
    assert names == {"solve_mip", "solve_qp", "solve_model_text", "verify_model_solution", "get_pricing_and_limits"}
    # Mandatory Anthropic & OpenAI directory annotations on every tool
    for t in tools:
        ann = t.get("annotations") or {}
        assert ann.get("title")
        assert ann.get("readOnlyHint") is True
        assert ann.get("destructiveHint") is False
        assert ann.get("idempotentHint") is True
        assert ann.get("openWorldHint") is False

    # Solve staffing MIP via MCP tools/call
    mip_args = {
        "name": "staffing",
        "sense": "minimize",
        "variables": [
            {"name": "early", "obj": 85, "lb": 0, "vtype": "integer"},
            {"name": "late", "obj": 75, "lb": 0, "vtype": "integer"},
            {"name": "both", "obj": 140, "lb": 0, "ub": 2, "vtype": "integer"},
        ],
        "constraints": [
            {"name": "need_early", "terms": {"early": 1, "both": 1}, "lb": 4},
            {"name": "need_late", "terms": {"late": 1, "both": 1}, "lb": 2},
        ],
        "seconds": 5.0,
        "verify": True,
    }
    code, call = _http_json(
        f"{live_server}/mcp",
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "solve_mip", "arguments": mip_args}},
    )
    assert code == 200
    res = call["result"]["structuredContent"]
    assert res["status"] == "optimal"
    assert res["objective"] == 450.0
    assert res["solution"] == {"early": 2.0, "late": 0.0, "both": 2.0}
    assert res["verification"]["primal_exact_ok"] is True
    assert res["verification"]["proof_bundle_verified"] is True
    assert res["solvezilla"]["tier"] == "free_hosted"
    assert "solvezilla.com/#get-started" in res["solvezilla"]["run_locally_with_ai"]
    assert "solvezilla.com/#pricing" in res["solvezilla"]["pricing_and_pro"]
    assert "license.solvezilla.com" in res["solvezilla"]["manage_license"]


def test_rest_qp_lp_file_and_verify(live_server: str):
    # 1. Convex QP: min 0.5*(2*x^2 + 2*y^2) - 2*x - 4*y s.t. x + y = 2, x,y >= 0 => x=0.5, y=1.5, obj = 0.25+2.25-1-6 = -4.5
    qp_body = {
        "variables": [
            {"name": "x", "obj": -2, "lb": 0},
            {"name": "y", "obj": -4, "lb": 0},
        ],
        "quad_objective": [["x", "x", 2], ["y", "y", 2]],
        "constraints": [{"name": "sum2", "terms": {"x": 1, "y": 1}, "eq": 2}],
    }
    code, qres = _http_json(f"{live_server}/v1/solve/qp", qp_body)
    assert code == 200 and qres["status"] == "optimal"
    assert abs(qres["objective"] - (-4.5)) < 1e-6

    # 1b. 3-variable QP with 3 diagonal terms must never trigger 3x3 ambiguity
    qp3_body = {
        "variables": [
            {"name": "x", "obj": -2, "lb": 0},
            {"name": "y", "obj": -4, "lb": 0},
            {"name": "z", "obj": -6, "lb": 0},
        ],
        "quad_objective": [["x", "x", 2], ["y", "y", 2], ["z", "z", 2]],
        "constraints": [{"name": "sum3", "terms": {"x": 1, "y": 1, "z": 1}, "eq": 3}],
    }
    code, q3res = _http_json(f"{live_server}/v1/solve/qp", qp3_body)
    assert code == 200 and q3res["status"] == "optimal"
    assert abs(q3res["objective"] - (-11.0)) < 1e-6

    # 1b2. Friendly sense/rhs alias and structured error hints
    code, alias_res = _http_json(
        f"{live_server}/v1/solve/mip",
        {
            "sense": "min",
            "variables": [{"name": "x", "obj": 3, "lb": 0, "type": "integer"}],
            "constraints": [{"name": "c", "terms": {"x": 1}, "sense": ">=", "rhs": 2}],
        },
    )
    assert code == 200 and alias_res["status"] == "optimal" and alias_res["objective"] == 6.0

    code, err_res = _http_json(
        f"{live_server}/v1/solve/mip",
        {
            "variables": [{"name": "x", "obj": 1}],
            "constraints": [{"name": "bad", "terms": {"missing_var": 1}, "lb": 1}],
        },
    )
    assert code == 200 and err_res["status"] == "error" and "variables" in err_res.get("hint", "")

    # 1c. exact_verified must be False when only primal feasibility was checked (proof_bundle_verified is None)
    import solvezilla_mcp.worker as wmod
    from types import SimpleNamespace
    from fractions import Fraction

    fake_model = SimpleNamespace(
        variables=(SimpleNamespace(name="x"),),
        constraints=(),
        objective_if_feasible=lambda pt: Fraction(2),
    )
    fake_res = SimpleNamespace(status="optimal", objective=Fraction(2), bound=Fraction(2), point=(Fraction(2),), nodes=1)
    orig_check = wmod._run_exact_bundle_check
    wmod._run_exact_bundle_check = lambda m, r: {"primal_exact_ok": True, "proof_bundle_verified": None, "proof_format": None}
    try:
        fmt = wmod._format_solution(fake_model, fake_res, 0.01, 1, True)
        assert fmt["solvezilla"]["primal_verified"] is True
        assert fmt["solvezilla"]["exact_verified"] is False
    finally:
        wmod._run_exact_bundle_check = orig_check

    # 2. Raw LP file solve
    lp_text = (
        "Minimize\n  obj: 4 day + 5 night + 3 ot\n"
        "Subject To\n  c1: 2 day + 1 night + 1 ot >= 5\n"
        "Bounds\n  day >= 0\n  night >= 0\n  ot >= 0\n"
        "General\n  day night ot\nEnd\n"
    )
    code, lres = _http_json(f"{live_server}/v1/solve/file", {"format": "lp", "content": lp_text, "seconds": 5.0})
    assert code == 200 and lres["status"] == "optimal"
    assert lres["objective"] == 11.0
    assert lres["verification"]["proof_bundle_verified"] is True

    # 3. Independent verify_model_solution (valid & invalid)
    code, v_ok = _http_json(
        f"{live_server}/v1/verify",
        {"format": "lp", "content": lp_text, "solution": {"day": 2, "night": 0, "ot": 1}},
    )
    assert code == 200 and v_ok["feasible"] is True and v_ok["objective"] == 11.0

    code, v_bad = _http_json(
        f"{live_server}/v1/verify",
        {"format": "lp", "content": lp_text, "solution": {"day": 1, "night": 0, "ot": 1}},
    )
    assert code == 200 and v_bad["feasible"] is False and len(v_bad["violations"]) >= 1


def test_free_limits_enforced_and_upsells_returned(live_server: str):
    # Even if host has a founder license, sandboxed worker MUST enforce Free caps & return upsell!
    big_mip = {
        "variables": [{"name": f"x{i}", "obj": 1, "lb": 0, "ub": 1} for i in range(2050)],
        "constraints": [{"name": "c0", "terms": {"x0": 1, "x1": 1}, "lb": 1}],
    }
    code, res = _http_json(f"{live_server}/v1/solve/mip", big_mip)
    assert code == 200
    assert res["status"] == "free_limit_exceeded"
    assert "solvezilla.com/#get-started" in res["upgrade_options"]["run_locally_with_ai"]["starter_kit_url"]
    assert "pip install" in res["upgrade_options"]["self_hosted_pro"]["install"]
    assert "license.solvezilla.com" in res["upgrade_options"]["self_hosted_pro"]["url"]
    assert "solvezilla.com/#pricing" in res["upgrade_options"]["self_hosted_pro"]["pricing_url"]

    # Exceeding thread cap or time cap also returns clean upgrade guidance
    code, t_res = _http_json(
        f"{live_server}/v1/solve/mip",
        {"variables": [{"name": "x", "obj": 1}], "constraints": [], "threads": 4},
    )
    assert code == 200 and t_res["status"] == "free_limit_exceeded"

    code, s_res = _http_json(
        f"{live_server}/v1/solve/mip",
        {"variables": [{"name": "x", "obj": 1}], "constraints": [], "seconds": 30},
    )
    assert code == 200 and s_res["status"] == "free_limit_exceeded"


def test_openai_challenge_and_busy_upsell(live_server: str, monkeypatch):
    import solvezilla_mcp.server as srv

    monkeypatch.setenv("OPENAI_APPS_CHALLENGE_TOKEN", "openai-verify-token-demo")
    with urllib.request.urlopen(f"{live_server}/.well-known/openai-apps-challenge", timeout=10) as resp:
        assert resp.status == 200
        assert resp.read().decode("utf-8").strip() == "openai-verify-token-demo"

    # Simulate full solver queue -> busy payload points user to local AI starter kit
    acquired_all = []
    while srv._SOLVE_SEMAPHORE.acquire(blocking=False):
        acquired_all.append(True)
    try:
        busy = srv._run_sandboxed_worker("solve_mip", {"variables": [], "constraints": []})
        assert busy["status"] == "busy"
        assert "solvezilla.com/#get-started" in busy["local_ai_starter_url"]
        assert "run_locally_with_ai" in busy["next_steps"]
        assert "self_hosted_pro" in busy["next_steps"]
    finally:
        for _ in acquired_all:
            srv._SOLVE_SEMAPHORE.release()


def test_chunked_transfer_encoding_mcp_request(live_server: str):
    import http.client
    from urllib.parse import urlparse

    u = urlparse(live_server)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    payload = json.dumps({"jsonrpc": "2.0", "id": 99, "method": "initialize", "params": {}}).encode("utf-8")
    chunked = f"{len(payload):x}\r\n".encode("ascii") + payload + b"\r\n0\r\n\r\n"
    conn.putrequest("POST", "/mcp")
    conn.putheader("Content-Type", "application/json")
    conn.putheader("Accept", "application/json, text/event-stream")
    conn.putheader("Transfer-Encoding", "chunked")
    conn.endheaders()
    conn.send(chunked)
    resp = conn.getresponse()
    body = json.loads(resp.read().decode("utf-8"))
    conn.close()
    assert resp.status == 200
    assert body["id"] == 99
    assert body["result"]["serverInfo"]["name"] == "solvezilla-mcp"
