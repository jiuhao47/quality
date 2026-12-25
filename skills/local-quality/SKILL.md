---
name: local-quality
description: Check and format explicit files from a local coding task with Quality CLI or MCP.
---

# Local Quality

Follow the project's instructions and run its required tests separately.

Pass only this task's files, relative to the actual project or worktree.
Use `quality_check` directly. Use `quality_plan` when the worktree, configuration
or scope is unclear. For authorized edits, `quality_format` formats and checks
one worktree. Review its diff. Keep reviews read-only.

Without MCP, use the same file scope with the CLI. Add `--fix` only for
authorized formatting.

```sh
quality --project /path/to/project quick --compact -- src/app.py "docs/User Guide.md"
```

When an agent sees container paths, map the container root at server startup
on the host. Use the same alias for a Docker-free CLI preview.

```sh
quality --project /host/app mcp --path-alias /client/app
quality --project /host/app plan --path-alias /client/app -- /client/app/src/app.py
```

Quick covers hygiene and supported formatting plus Ruff for Python. Use
`type-check` for Python types or `lint-all` for applicable analysis. For one
check, pass MCP `capabilities` or CLI `check --capability NAME`. Module checks
can cover more than the selected files. For example, `rust:analysis` runs on
the owning Cargo project. Use `javascript:lint` or `typescript:types` for
ESLint or TypeScript. These need the project's configuration and dependencies.

Report findings (1) separately from incomplete coverage (2). Read `report_uri`
for full diagnostics and follow `next_uri` for additional pages. Use
`quality://checks` or `quality tools checks` for check names and scope.
Explain skips, `not_run` checks and blockers. Inspect the list of formatted
paths before retrying a failed write. Use `quality doctor` for
Docker issues. Only install components when authorized.
