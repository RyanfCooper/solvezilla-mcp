"""Sandboxed single-solve subprocess worker for SolveZilla Free MCP Server.

Reads one JSON request from stdin, enforces Free-tier structural limits, runs
SolveZilla with scrubbed license env vars (guaranteed Free enforcement), checks
the answer with independent exact rational verification (`solvezilla-checker` /
`talus_checker` when a proof bundle is written, plus exact primal check), and
writes one JSON response to stdout.
"""
from __future__ import annotations

import json
import math
import os
import resource
import sys
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from typing import Any

FREE_MAX_VARS = 2000
FREE_MAX_CONS = 2000
FREE_MAX_NNZ = 40000
FREE_MAX_NL_TERMS = 200
FREE_MAX_SECONDS = 10.0
FREE_MAX_THREADS = 1
MAX_MODEL_TEXT_BYTES = 262_144


def _apply_os_limits() -> None:
    """Apply hard per-solve OS resource limits inside the ephemeral worker."""
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (13, 14))
    except Exception:
        pass
    try:
        resource.setrlimit(resource.RLIMIT_FSIZE, (16 * 1024 * 1024, 16 * 1024 * 1024))
    except Exception:
        pass
    if sys.platform.startswith("linux"):
        try:
            mem_bytes = int(os.environ.get("MCP_WORKER_MEM_MB", "768")) * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (mem_bytes, mem_bytes))
        except Exception:
            pass


def _to_fraction(val: Any, label: str = "number") -> Fraction:
    if isinstance(val, bool):
        raise ValueError(f"Invalid {label}: boolean not allowed")
    if isinstance(val, int):
        return Fraction(val)
    if isinstance(val, float):
        if not math.isfinite(val):
            raise ValueError(f"Non-finite {label}: {val}")
        return Fraction(str(val))
    if isinstance(val, str):
        s = val.strip()
        if not s:
            raise ValueError(f"Empty {label}")
        return Fraction(s)
    raise ValueError(f"Unsupported {label} type: {type(val).__name__}")


def _opt_fraction(val: Any, label: str = "bound") -> Fraction | None:
    if val is None:
        return None
    if isinstance(val, str) and val.strip().lower() in ("", "none", "null", "inf", "+inf", "-inf"):
        low = val.strip().lower()
        if low in ("inf", "+inf", "-inf"):
            return None
        return None
    if isinstance(val, float) and math.isinf(val):
        return None
    return _to_fraction(val, label)


def _clean_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _upgrade_payload(reason: str, limits_used: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": "free_limit_exceeded",
        "error": reason,
        "limits_used": limits_used or {},
        "free_limits": {
            "max_variables": FREE_MAX_VARS,
            "max_constraints": FREE_MAX_CONS,
            "max_nonzeros": FREE_MAX_NNZ,
            "max_nonlinear_terms": FREE_MAX_NL_TERMS,
            "max_threads": FREE_MAX_THREADS,
            "hosted_max_seconds": FREE_MAX_SECONDS,
        },
        "upgrade_options": {
            "run_locally_with_ai": {
                "summary": "Download SolveZilla to your own computer and keep using it with Claude Code, Codex, or Antigravity — zero server queue, no 10-second cap, and 100% private local solves (Free up to 2,000 vars, unlimited with Pro).",
                "starter_kit_url": "https://solvezilla.com/#get-started",
                "install": "pip install --only-binary=:all: solvezilla",
            },
            "self_hosted_pro": {
                "summary": "Run your own unlimited multi-threaded SolveZilla solver locally or on your own server/container.",
                "install": "pip install --only-binary=:all: solvezilla",
                "pricing": "$99/mo or $999/yr per workstation or worker ($0 for verified Academic)",
                "pricing_url": "https://solvezilla.com/#pricing",
                "url": "https://license.solvezilla.com/account",
            },
            "academic": {
                "pricing": "$0 for verified students and faculty",
                "url": "https://license.solvezilla.com/academic",
            },
            "hosted_cloud_pro": {
                "summary": "Need larger models, longer time limits, or dedicated multi-threaded remote workers?",
                "pricing": "Transparent flat worker pricing — a fraction of legacy commercial solvers",
                "url": "https://solvezilla.com/licensing/",
            },
        },
    }


def _tier_footer(
    n_vars: int,
    n_cons: int,
    n_nnz: int,
    exact_verified: bool,
    primal_verified: bool = False,
    status: str = "",
) -> dict[str, Any]:
    footer: dict[str, Any] = {
        "tier": "free_hosted",
        "exact_verified": exact_verified,
        "primal_verified": primal_verified,
        "limits_used": {
            "variables": n_vars,
            "constraints": n_cons,
            "nonzeros": n_nnz,
            "threads": 1,
        },
        "free_caps": {
            "variables": FREE_MAX_VARS,
            "constraints": FREE_MAX_CONS,
            "nonzeros": FREE_MAX_NNZ,
            "hosted_seconds": FREE_MAX_SECONDS,
        },
        "run_locally_with_ai": "https://solvezilla.com/#get-started",
        "pricing_and_pro": "https://solvezilla.com/#pricing",
        "manage_license": "https://license.solvezilla.com/account",
        "scale_up": (
            "Want unlimited solve time on your own machine with Claude Code, Codex, or Antigravity, "
            "or >2,000 variables and multi-threading? Start locally at https://solvezilla.com/#get-started "
            "(`pip install solvezilla`) or activate Pro ($99/mo, $0 Academic) at https://solvezilla.com/#pricing."
        ),
    }
    if status == "time_limit":
        footer["time_limit_guidance"] = (
            "Reached the 10-second cap on the shared Free hosted server. Run SolveZilla locally on your own computer "
            "(https://solvezilla.com/#get-started) for longer single-thread Free solves, or upgrade to multi-threaded Pro "
            "(https://solvezilla.com/#pricing)."
        )
    return footer


def _build_linear_model(spec: dict[str, Any]):
    from talusbound import Constraint, LinearModel, Variable

    raw_vars = spec.get("variables")
    if not isinstance(raw_vars, list) or not raw_vars:
        raise ValueError("`variables` must be a non-empty list")
    if len(raw_vars) > FREE_MAX_VARS:
        return None, _upgrade_payload(
            f"Model has {len(raw_vars)} variables, exceeding the Free cap of {FREE_MAX_VARS}.",
            {"variables": len(raw_vars)},
        )

    raw_cons = spec.get("constraints") or []
    if not isinstance(raw_cons, list):
        raise ValueError("`constraints` must be a list")
    if len(raw_cons) > FREE_MAX_CONS:
        return None, _upgrade_payload(
            f"Model has {len(raw_cons)} constraints, exceeding the Free cap of {FREE_MAX_CONS}.",
            {"variables": len(raw_vars), "constraints": len(raw_cons)},
        )

    name_to_idx: dict[str, int] = {}
    vars_list = []
    for idx, v in enumerate(raw_vars):
        if not isinstance(v, dict) or not v.get("name"):
            raise ValueError(f"Variable at index {idx} must be an object with a non-empty `name`")
        vname = str(v["name"])
        if vname in name_to_idx:
            raise ValueError(f"Duplicate variable name: {vname!r}")
        name_to_idx[vname] = idx
        vtype = str(v.get("vtype", v.get("type", "continuous"))).strip().lower()
        if vtype in ("binary", "bin", "b"):
            is_int = True
            lb = _opt_fraction(v.get("lb", 0), f"{vname}.lb")
            ub = _opt_fraction(v.get("ub", 1), f"{vname}.ub")
            lb = Fraction(0) if lb is None else max(Fraction(0), lb)
            ub = Fraction(1) if ub is None else min(Fraction(1), ub)
        elif vtype in ("integer", "int", "i"):
            is_int = True
            lb = _opt_fraction(v.get("lb", 0), f"{vname}.lb")
            ub = _opt_fraction(v.get("ub", None), f"{vname}.ub")
        elif vtype in ("continuous", "cont", "c", ""):
            is_int = False
            lb = _opt_fraction(v.get("lb", 0), f"{vname}.lb")
            ub = _opt_fraction(v.get("ub", None), f"{vname}.ub")
        else:
            raise ValueError(f"Unsupported vtype {vtype!r} for variable {vname!r}")
        obj_c = _to_fraction(v.get("obj", 0), f"{vname}.obj")
        vars_list.append(Variable(vname, obj_c, lb, ub, is_int))

    cons_list = []
    nnz = 0
    for cidx, c in enumerate(raw_cons):
        if not isinstance(c, dict):
            raise ValueError(f"Constraint at index {cidx} must be an object")
        cname = str(c.get("name") or f"c{cidx}")
        terms_raw = c.get("terms")
        if not isinstance(terms_raw, dict) or not terms_raw:
            raise ValueError(f"Constraint {cname!r} must have a non-empty `terms` object mapping variable names to coefficients")
        terms: dict[int, Fraction] = {}
        for k, val in terms_raw.items():
            if k not in name_to_idx:
                raise ValueError(f"Constraint {cname!r} references unknown variable {k!r}")
            fv = _to_fraction(val, f"{cname}.{k}")
            if fv != 0:
                terms[name_to_idx[k]] = fv
        nnz += len(terms)
        if nnz > FREE_MAX_NNZ:
            return None, _upgrade_payload(
                f"Model exceeds the Free cap of {FREE_MAX_NNZ:,} nonzeros.",
                {"variables": len(vars_list), "constraints": len(raw_cons), "nonzeros": nnz},
            )
        if "eq" in c and c["eq"] is not None:
            eq_v = _to_fraction(c["eq"], f"{cname}.eq")
            lo, hi = eq_v, eq_v
        elif "sense" in c and "rhs" in c and c["rhs"] is not None:
            s_raw = str(c["sense"]).strip().lower()
            rhs_v = _to_fraction(c["rhs"], f"{cname}.rhs")
            if s_raw in ("<=", "le", "l"):
                lo, hi = None, rhs_v
            elif s_raw in (">=", "ge", "g"):
                lo, hi = rhs_v, None
            elif s_raw in ("==", "=", "eq", "e"):
                lo, hi = rhs_v, rhs_v
            else:
                raise ValueError(f"Constraint {cname!r} has invalid sense {c['sense']!r}; use '<=', '>=', or '==' (or lb/ub/eq)")
        else:
            lo = _opt_fraction(c.get("lb", c.get("ge", None)), f"{cname}.lb")
            hi = _opt_fraction(c.get("ub", c.get("le", None)), f"{cname}.ub")
        if lo is None and hi is None:
            raise ValueError(f"Constraint {cname!r} must specify at least one of `lb`/`ge`, `ub`/`le`, or `eq`")
        cons_list.append(Constraint(cname, terms, lo, hi))

    sense = str(spec.get("sense", "minimize")).strip().lower()
    if sense not in ("minimize", "min", "maximize", "max"):
        raise ValueError(f"Invalid sense {sense!r}; use 'minimize' or 'maximize'")
    maximize = sense in ("maximize", "max")
    offset = _to_fraction(spec.get("offset", 0), "offset")
    model = LinearModel(
        variables=tuple(vars_list),
        constraints=tuple(cons_list),
        offset=offset,
        maximize=maximize,
    )
    return (model, nnz), None


def _build_qp_model(spec: dict[str, Any]):
    from talusbound import Constraint
    from talusbound.conic_model import ConicModel, ConicVariable

    raw_vars = spec.get("variables")
    if not isinstance(raw_vars, list) or not raw_vars:
        raise ValueError("`variables` must be a non-empty list")
    if len(raw_vars) > FREE_MAX_VARS:
        return None, _upgrade_payload(
            f"QP has {len(raw_vars)} variables, exceeding the Free cap of {FREE_MAX_VARS}.",
            {"variables": len(raw_vars)},
        )

    raw_cons = spec.get("constraints") or []
    if len(raw_cons) > FREE_MAX_CONS:
        return None, _upgrade_payload(
            f"QP has {len(raw_cons)} constraints, exceeding the Free cap of {FREE_MAX_CONS}.",
            {"variables": len(raw_vars), "constraints": len(raw_cons)},
        )

    name_to_idx: dict[str, int] = {}
    vars_list = []
    for idx, v in enumerate(raw_vars):
        vname = str(v["name"])
        if vname in name_to_idx:
            raise ValueError(f"Duplicate variable name: {vname!r}")
        name_to_idx[vname] = idx
        lb = _opt_fraction(v.get("lb", None), f"{vname}.lb")
        ub = _opt_fraction(v.get("ub", None), f"{vname}.ub")
        lin_c = _to_fraction(v.get("obj", 0), f"{vname}.obj")
        vars_list.append(ConicVariable(vname, lin_c, lb, ub, False))

    cons_list = []
    nnz = 0
    for cidx, c in enumerate(raw_cons):
        cname = str(c.get("name") or f"c{cidx}")
        terms = {}
        for k, val in (c.get("terms") or {}).items():
            if k not in name_to_idx:
                raise ValueError(f"Constraint {cname!r} references unknown variable {k!r}")
            fv = _to_fraction(val, f"{cname}.{k}")
            if fv != 0:
                terms[name_to_idx[k]] = fv
        nnz += len(terms)
        if "eq" in c and c["eq"] is not None:
            eq_v = _to_fraction(c["eq"], f"{cname}.eq")
            lo, hi = eq_v, eq_v
        elif "sense" in c and "rhs" in c and c["rhs"] is not None:
            s_raw = str(c["sense"]).strip().lower()
            rhs_v = _to_fraction(c["rhs"], f"{cname}.rhs")
            if s_raw in ("<=", "le", "l"):
                lo, hi = None, rhs_v
            elif s_raw in (">=", "ge", "g"):
                lo, hi = rhs_v, None
            elif s_raw in ("==", "=", "eq", "e"):
                lo, hi = rhs_v, rhs_v
            else:
                raise ValueError(f"Constraint {cname!r} has invalid sense {c['sense']!r}; use '<=', '>=', or '==' (or lb/ub/eq)")
        else:
            lo = _opt_fraction(c.get("lb", c.get("ge", None)), f"{cname}.lb")
            hi = _opt_fraction(c.get("ub", c.get("le", None)), f"{cname}.ub")
        if lo is None and hi is None:
            raise ValueError(f"Constraint {cname!r} must specify at least one of `lb`/`ge`, `ub`/`le`, or `eq`")
        cons_list.append(Constraint(cname, terms, lo, hi))

    raw_q = spec.get("quad_objective") or []
    if not isinstance(raw_q, list):
        raise ValueError("`quad_objective` must be a list of [var_i, var_j, coeff] triples (representing 0.5 * x^T Q x)")
    quad_terms = []
    for qitem in raw_q:
        if not isinstance(qitem, (list, tuple)) or len(qitem) != 3:
            raise ValueError("Each `quad_objective` entry must be [var_i, var_j, coeff]")
        vi, vj, cv = str(qitem[0]), str(qitem[1]), _to_fraction(qitem[2], "quad_coeff")
        if vi not in name_to_idx or vj not in name_to_idx:
            raise ValueError(f"Unknown variable in quad_objective: {vi!r}, {vj!r}")
        if cv != 0:
            i, j = name_to_idx[vi], name_to_idx[vj]
            quad_terms.append((i, j, cv))
            if i != j:
                quad_terms.append((j, i, cv))
    nnz += len(quad_terms)
    if nnz > FREE_MAX_NNZ:
        return None, _upgrade_payload(
            f"QP exceeds the Free cap of {FREE_MAX_NNZ:,} nonzeros.",
            {"variables": len(vars_list), "constraints": len(cons_list), "nonzeros": nnz},
        )

    sense = str(spec.get("sense", "minimize")).strip().lower()
    maximize = sense in ("maximize", "max")
    offset = _to_fraction(spec.get("offset", 0), "offset")
    model = ConicModel(
        variables=tuple(vars_list),
        linear_constraints=tuple(cons_list),
        quad_objective=tuple(quad_terms),
        quad_format="triplets",
        offset=offset,
        maximize=maximize,
        name=str(spec.get("name") or "mcp_qp")[:64],
    )
    return (model, nnz), None


def _run_exact_bundle_check(model: Any, res: Any, deadline_s: float = 4.0) -> dict[str, Any]:
    out: dict[str, Any] = {"primal_exact_ok": None, "proof_bundle_verified": None, "proof_format": None}
    if getattr(res, "point", None) is not None and hasattr(model, "objective_if_feasible"):
        ex = model.objective_if_feasible(res.point)
        out["primal_exact_ok"] = bool(ex is not None and ex == res.objective)
    st = str(res.status)
    if st in ("optimal", "infeasible", "unbounded", "optimal_within_tolerance", "gap_limit"):
        try:
            try:
                from solvezilla_checker import verify_bundle
            except ImportError:
                from talus_checker import verify_bundle
            from talusbound.certificate_coverage import write_proof_bundle

            with tempfile.TemporaryDirectory() as td:
                bdir = Path(td) / "bundle"
                rep = write_proof_bundle(model, res, bdir, deadline=time.monotonic() + deadline_s)
                if rep.get("written"):
                    vb = verify_bundle(bdir)
                    out["proof_bundle_verified"] = bool(vb.get("verified"))
                    out["proof_format"] = rep.get("format")
        except Exception:
            pass
    return out


def _format_solution(model: Any, res: Any, solve_s: float, n_nnz: int, do_verify: bool) -> dict[str, Any]:
    n_vars = len(model.variables)
    n_cons = len(getattr(model, "constraints", getattr(model, "linear_constraints", ())))
    ver = _run_exact_bundle_check(model, res) if do_verify else {"primal_exact_ok": None, "proof_bundle_verified": None, "proof_format": None}

    sol_map = None
    if getattr(res, "point", None) is not None:
        # Include all nonzero values (and all values when n_vars <= 200) for compact LLM readability.
        full_map = {}
        nz_only = n_vars > 200
        for v, val in zip(model.variables, res.point):
            if nz_only and val == 0:
                continue
            full_map[v.name] = _clean_float(val)
        sol_map = full_map

    obj_f = _clean_float(res.objective)
    bnd_f = _clean_float(res.bound)
    gap = None
    if obj_f is not None and bnd_f is not None:
        gap = 0.0 if obj_f == bnd_f else abs(obj_f - bnd_f) / max(1.0, abs(obj_f))

    proof_ok = ver["proof_bundle_verified"] is True
    primal_ok = ver["primal_exact_ok"] is True
    return {
        "status": str(res.status),
        "objective": obj_f,
        "objective_exact": str(res.objective) if res.objective is not None else None,
        "bound": bnd_f,
        "relative_gap": round(gap, 8) if gap is not None else None,
        "solve_seconds": round(solve_s, 5),
        "nodes": int(getattr(res, "nodes", 0) or 0),
        "solution": sol_map,
        "solution_omitted_zeros": bool(sol_map is not None and n_vars > 200),
        "verification": ver,
        "solvezilla": _tier_footer(
            n_vars,
            n_cons,
            n_nnz,
            exact_verified=proof_ok,
            primal_verified=primal_ok,
            status=str(res.status),
        ),
    }


def _handle_request(req: dict[str, Any]) -> dict[str, Any]:
    from talusbound import LicenseError, read_lp, read_mps, solve

    action = str(req.get("action", "")).strip()
    args = req.get("args") or {}

    req_threads = int(args.get("threads", 1) or 1)
    if req_threads > FREE_MAX_THREADS:
        return _upgrade_payload(
            f"Requested {req_threads} threads; SolveZilla Free supports 1 thread.",
            {"requested_threads": req_threads},
        )
    req_sec = float(args.get("seconds", FREE_MAX_SECONDS))
    if req_sec <= 0:
        raise ValueError("`seconds` must be positive")
    if req_sec > FREE_MAX_SECONDS:
        return _upgrade_payload(
            f"Requested {req_sec:g} s time limit; hosted Free tier caps solves at {FREE_MAX_SECONDS:g} s.",
            {"requested_seconds": req_sec},
        )
    rel_gap = _to_fraction(args.get("relative_gap", 0), "relative_gap")
    if rel_gap < 0:
        raise ValueError("`relative_gap` must be >= 0")
    do_verify = bool(args.get("verify", True))

    if action == "solve_mip":
        built, upg = _build_linear_model(args)
        if upg is not None:
            return upg
        model, nnz = built
        t0 = time.perf_counter()
        try:
            res = solve(model, seconds=req_sec, threads=1, relative_gap=rel_gap)
        except LicenseError as exc:
            return _upgrade_payload(str(exc), {"variables": len(model.variables), "constraints": len(model.constraints), "nonzeros": nnz})
        return _format_solution(model, res, time.perf_counter() - t0, nnz, do_verify)

    if action == "solve_qp":
        built, upg = _build_qp_model(args)
        if upg is not None:
            return upg
        model, nnz = built
        t0 = time.perf_counter()
        try:
            res = solve(model, seconds=req_sec, threads=1, relative_gap=rel_gap or Fraction(1, 10**6))
        except LicenseError as exc:
            return _upgrade_payload(str(exc), {"variables": len(model.variables), "constraints": len(model.linear_constraints), "nonzeros": nnz})
        return _format_solution(model, res, time.perf_counter() - t0, nnz, do_verify)

    if action == "solve_model_text":
        fmt = str(args.get("format", "lp")).strip().lower()
        content = args.get("content")
        if fmt not in ("lp", "mps"):
            raise ValueError("`format` must be 'lp' or 'mps'")
        if not isinstance(content, str) or not content.strip():
            raise ValueError("`content` must be a non-empty LP or MPS string")
        raw_bytes = content.encode("utf-8")
        if len(raw_bytes) > MAX_MODEL_TEXT_BYTES:
            return _upgrade_payload(
                f"Model text is {len(raw_bytes):,} bytes, exceeding the hosted Free limit of {MAX_MODEL_TEXT_BYTES:,} bytes.",
                {"payload_bytes": len(raw_bytes)},
            )
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / f"model.{fmt}"
            p.write_bytes(raw_bytes)
            model = read_lp(str(p)) if fmt == "lp" else read_mps(str(p))
        nnz = sum(len(c.terms) for c in model.constraints)
        if len(model.variables) > FREE_MAX_VARS or len(model.constraints) > FREE_MAX_CONS or nnz > FREE_MAX_NNZ:
            return _upgrade_payload(
                f"Model has {len(model.variables)} vars, {len(model.constraints)} constraints, {nnz} nonzeros — exceeding Free limits.",
                {"variables": len(model.variables), "constraints": len(model.constraints), "nonzeros": nnz},
            )
        t0 = time.perf_counter()
        try:
            res = solve(model, seconds=req_sec, threads=1, relative_gap=rel_gap)
        except LicenseError as exc:
            return _upgrade_payload(str(exc), {"variables": len(model.variables), "constraints": len(model.constraints), "nonzeros": nnz})
        return _format_solution(model, res, time.perf_counter() - t0, nnz, do_verify)

    if action == "verify_model_solution":
        cand = args.get("solution")
        if not isinstance(cand, dict):
            raise ValueError("`solution` must be an object mapping variable names to numeric values")
        if "content" in args and args["content"]:
            fmt = str(args.get("format", "lp")).strip().lower()
            raw_bytes = str(args["content"]).encode("utf-8")
            if len(raw_bytes) > MAX_MODEL_TEXT_BYTES:
                return _upgrade_payload("Model exceeds hosted Free payload limit.", {"payload_bytes": len(raw_bytes)})
            with tempfile.TemporaryDirectory() as td:
                p = Path(td) / f"model.{fmt}"
                p.write_bytes(raw_bytes)
                model = read_lp(str(p)) if fmt == "lp" else read_mps(str(p))
            nnz = sum(len(c.terms) for c in model.constraints)
        else:
            built, upg = _build_linear_model(args)
            if upg is not None:
                return upg
            model, nnz = built

        pt = []
        violations = []
        for v in model.variables:
            raw_x = cand.get(v.name, 0)
            qx = _to_fraction(raw_x, f"solution[{v.name}]")
            pt.append(qx)
            if v.integer and qx.denominator != 1:
                violations.append(f"integrality: {v.name}={qx} is not an integer")
            if v.lower is not None and qx < v.lower:
                violations.append(f"lower bound: {v.name}={qx} < {v.lower}")
            if v.upper is not None and qx > v.upper:
                violations.append(f"upper bound: {v.name}={qx} > {v.upper}")
        for c in model.constraints:
            lhs = sum((coeff * pt[idx] for idx, coeff in c.terms.items()), Fraction(0))
            if c.lower is not None and lhs < c.lower:
                violations.append(f"constraint {c.name}: {lhs} < {c.lower}")
            if c.upper is not None and lhs > c.upper:
                violations.append(f"constraint {c.name}: {lhs} > {c.upper}")
            if len(violations) >= 20:
                break

        exact_obj = model.objective_if_feasible(tuple(pt))
        feasible = exact_obj is not None and not violations
        return {
            "feasible": feasible,
            "objective": _clean_float(exact_obj) if feasible else None,
            "objective_exact": str(exact_obj) if feasible else None,
            "violations": violations,
            "solvezilla": _tier_footer(len(model.variables), len(model.constraints), nnz, feasible, primal_verified=feasible),
        }

    raise ValueError(f"Unknown action: {action!r}")


def _error_hint(exc: Exception) -> str:
    msg = str(exc).lower()
    if "positive semidefinite" in msg or "psd" in msg or "nonconvex" in msg or "indefinite" in msg:
        return (
            "Hosted solve_qp requires a convex quadratic objective (Q positive semidefinite for minimize, "
            "negative semidefinite for maximize; remember quad_objective represents 0.5 * x^T Q x). "
            "For nonconvex QP/NLP/MINLP, install SolveZilla locally: https://solvezilla.com/#get-started."
        )
    if "unknown variable" in msg:
        return "Every variable referenced in `constraints[].terms` or `quad_objective` must be declared in `variables` with an exact matching `name`."
    if "must specify at least one of" in msg or "invalid sense" in msg:
        return "Specify constraint bounds using `lb` (>=), `ub` (<=), or `eq` (==) — or `sense` ('<=','>=','==') with `rhs`."
    if "quad_objective" in msg:
        return "Pass `quad_objective` as a list of [var_i, var_j, Q_ij] entries representing 0.5 * x^T Q x (e.g. [['x','x',2]] for x^2)."
    if "vtype" in msg:
        return "Use `vtype` in {'continuous', 'integer', 'binary'}."
    return "Check input field names and numeric bounds against the tool schema, or call `get_pricing_and_limits` for hosted caps."


def main() -> None:
    _apply_os_limits()
    try:
        raw = sys.stdin.read()
        req = json.loads(raw)
        resp = _handle_request(req)
        print(json.dumps(resp))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}", "hint": _error_hint(exc)}))
        sys.exit(0)


if __name__ == "__main__":
    main()
