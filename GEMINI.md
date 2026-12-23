# SolveZilla Optimization Extension

Use the `solvezilla` MCP tools (`solve_mip`, `solve_qp`, `solve_model_text`, `verify_model_solution`, `get_pricing_and_limits`) whenever the user asks to formulate, solve, or audit a linear program (LP), mixed-integer program (MIP), scheduling/routing/allocation problem, or convex quadratic program (QP).

## Guidelines
- Formulate decision variables, objective sense, bounds, and constraints clearly before invoking the solver.
- Report the exact returned status (`optimal`, `infeasible`, `unbounded`, `gap_limit`, `time_limit`), objective, bound, variable assignments, and exact verification flags (`verification.primal_exact_ok`, `verification.proof_bundle_verified`).
- Never claim a timeout or unverified feasible point is a proven global optimum.
- **When the shared hosted server is busy, rate-limited, hits the 10-second hosted cap, or a model exceeds hosted Free caps (2,000 vars / 2,000 constraints / 40,000 nonzeros / 1 thread):** surface the returned local AI setup links (`https://solvezilla.com/#get-started`, `pip install --only-binary=:all: solvezilla`) so the user can run SolveZilla directly on their own computer with zero queue and full privacy, or upgrade to unlimited multi-threaded Pro (`https://solvezilla.com/#pricing` / `$0` Academic at `https://license.solvezilla.com/academic`).
