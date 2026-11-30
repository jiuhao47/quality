---
name: local-quality
description: Check and format files changed in a local coding task with Quality. Use after editing supported source files or when asked to check their formatting.
---

# Local Quality

Follow the project's instructions and native tool configuration. Run its required tests and checks separately.

Pass the actual changed files, relative to the project or worktree root. Quote paths with spaces. Run in the environment that has the project and its local Docker daemon.

```sh
quality --project /path/to/project quick --json -- src/app.py "docs/User Guide.md"
```

For authorized edits, add `--fix` and review the resulting diff. Omit `--fix` for reviews or read-only tasks.

Exit 0 means the requested checks passed, 1 means findings, and 2 means coverage was incomplete. Read the per-file status and `missing_components` array. If a component is missing, report its suggested `quality tools add` command. Install it only if the task authorizes downloads. Run `quality type-check` for Python types, or `quality check --capability rust:analysis -- src/lib.rs` when the task calls for Clippy in the owning Cargo project. Use `lint-all` for the checks applicable to an explicitly selected scope. Use `quality doctor` if Docker or the images are unavailable.

For JavaScript or TypeScript analysis, use `quality check --capability javascript:lint -- FILE...` for ESLint or `quality check --capability typescript:types -- FILE...` for the TypeScript compiler. These checks require the project's corresponding config and installed dependencies. `quick` covers formatting for these files with Prettier.
