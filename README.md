# Quality

Check and format the files your coding agent just edited. Install the formats
and checks you use, then run them locally with versioned Docker components.

Requires Linux x86-64, Python 3.11+, and a local Docker Engine.

## Get started

For MCP, use a source checkout. The public v0.0.2 tag includes MCP and
has no binary release. These commands pin that version. If you already
have a checkout, start with the build step in your checkout instead.

```sh
git clone --branch v0.0.2 --depth 1 https://github.com/jiuhao47/quality.git
cd quality
./quality build core
./quality --project "$PWD" quick -- quality.py
export PATH="$PWD:$PATH"
```

Configure your MCP client with the absolute path to this checkout's
`quality` executable. For an interactive smoke test, run
`./quality --project "$PWD" mcp` and send one JSON object per line on stdin.

```jsonl
{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"example","version":"1"}}}
{"jsonrpc":"2.0","method":"notifications/initialized"}
{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"quality_plan","arguments":{"files":["quality.py"]}}}
{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"quality_check","arguments":{"files":["quality.py"]}}}
```

The preview should return `planned` and the check should return `passed`.
The remainder of this guide describes the current checkout. For the
older CLI without MCP, use the [v0.0.1 release](https://github.com/jiuhao47/quality/releases/tag/v0.0.1)
and its [versioned documentation](https://github.com/jiuhao47/quality/tree/v0.0.1).

```sh
curl -fsSLO https://github.com/jiuhao47/quality/releases/download/v0.0.1/install.sh &&
  sh install.sh --agents codex,claude-code,opencode
```

Without `--tools`, the installer provides Core: text and syntax checks, Ruff,
gofmt, and shfmt. `--with-full` or `quality tools add full` installs every component.
Installed components and shared OCI layers are reused.

## Use Quality with an agent

Run `quality --project /absolute/project mcp` as a local stdio server.
The client starts the process. Python's standard library is sufficient.
Bind each server to a trusted workspace. For example, register a read-only
server in Codex with the following command.

```sh
codex mcp add quality -- quality --project /absolute/project mcp
```

For clients with JSON configuration, use a command and argument array.
Replace the path with your own. The installer option `--agents` installs
a Skill and leaves MCP client configuration alone. Upgrades preserve
existing Skill files. See the [current Skill](skills/local-quality/SKILL.md)
for the new commands.

```json
{
  "mcpServers": {
    "quality": {
      "command": "quality",
      "args": ["--project", "/absolute/project", "mcp"]
    }
  }
}
```

| MCP tool         | Use                                                                                            | Example arguments                                  |
| ---------------- | ---------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| `quality_check`  | Check files directly, using `quick` by default                                                 | `{"files":["app.py","docs/User Guide.md"]}`        |
| `quality_plan`   | Preview files, applicable checks, module coverage and discovered configurations without Docker | `{"files":["crate/src/lib.rs"],"mode":"lint-all"}` |
| `quality_format` | Format explicit files and run quick checks in one worktree                                     | `{"files":["app.py"]}`                             |

To expose `quality_format`, append `--allow-format` after `mcp`. Require
approval for edits in your client. The server accepts no shell commands,
network switches, image overrides or project overrides from tool arguments.
Tools may load project configuration or plugins, so use trusted projects.
Read-only checks mount the project read-only. Host image downloads follow
your Docker profile.

For checks and previews, choose `quick`, `format-check`, `check`, `hygiene`,
`type-check`, `go-vet` or `lint-all` as the mode. For specific checks, use
`{"files":["app.py"],"capabilities":["python:types"]}` to select `check`
mode. The resource `quality://capabilities` lists accepted names. Read
`quality://checks` or run `quality tools checks` without Docker to see the
component, install aliases, tools, configuration and scope for each check.

Clients can request progress notifications with a progress token. Successful
checks normally return just `{"status":"passed","checked":2}`. Findings
return `issues`. Skipped files, missing components and environment blockers
make coverage `incomplete` and set `isError`. An unresolved import diagnosed
by Pyright remains a finding with a hint to check the project environment.
A preview can run during a read-only check. Formatting holds both operations
until its workers finish.

Default MCP summaries share an 8 KiB response budget across worktrees.
Large results include counts, examples and a `report_uri`. Read it with
`resources/read` in the same session. Small reports return the original
JSON object. For paged reports, follow `next_uri` until absent. Each record
gives a JSON `path` of keys and array indexes and the corresponding `value`.
Join split strings in `offset` order. The server keeps up to eight reports
and 16 MiB total. A report too large to cache returns `report_error` and
retains the changed paths when they fit. Clients without resource support
can set `"details":true` on the initial check or format call. Avoid rerunning
a write just to read its report.

### Preview scope or request a compact CLI report

```sh
quality --project /absolute/project plan --json -- app.py README.md
quality --project /absolute/project quick --compact --progress -- app.py README.md
quality --project /absolute/project check --compact --details --capability python:types -- app.py
```

MCP, `plan` and `--compact` require explicit files. They resolve paths under
the chosen root and group files by the nearest nested Git repository or
worktree. Files outside the root, symlinks, excluded files and empty
selections produce incomplete coverage. Read-only checks still run on
eligible files. Agent writes require one worktree and a formatter for every
selected file. A preview lists configuration files found on disk. Execution
checks native ignore rules and component availability. If a formatter fails
after writing, inspect the changed paths and diagnostics. Preflight does
not roll back changes.

When the same project has a different absolute path in a client container,
supply a trusted alias at startup. For example,
`quality --project /host/app mcp --path-alias /client/app` maps
`/client/app/src/main.py` to `/host/app/src/main.py`. The same option works
after `plan` and with `--compact`. It does not start the client container
or install its dependencies.

Optionally document project checks in `quality.toml`. Plans display these
instructions as project-provided text. Quality never executes them or claims
they passed.

```toml
[quality]
verification = ["Run the integration suite with the project's Python environment."]
```

## Install the tools you use

| Capability                                                            | Tools                                                           |
| --------------------------------------------------------------------- | --------------------------------------------------------------- |
| `markdown`, `json`, `yaml`, `javascript`, `typescript`, `css`, `html` | Shared Prettier component                                       |
| `rust`                                                                | Rustfmt, using the project's Cargo edition                      |
| `cpp`                                                                 | clang-format                                                    |
| `java`                                                                | google-java-format and Java runtime                             |
| `python:types`                                                        | Pyright                                                         |
| `javascript:lint`                                                     | ESLint with the project's configuration                         |
| `typescript:types`                                                    | TypeScript compiler with `tsconfig.json` and project references |
| `go:analysis`                                                         | Go SDK, Go vet, Staticcheck                                     |
| `rust:analysis`                                                       | Cargo, Rust compiler, Clippy, and the shared Rustfmt libraries  |
| `cpp:analysis`, `shell:lint`, `yaml:lint`                             | cppcheck, ShellCheck, and yamllint, installed independently     |
| `markdown:lint`, `dockerfile:lint`                                    | markdownlint and Hadolint, installed independently              |
| `github-actions:lint`                                                 | actionlint and zizmor                                           |
| `vue`, `graphql`, `graphql:check`                                     | Prettier formatting and GraphQL syntax/format checks            |
| `java:lint`, `sql:lint`                                               | Checkstyle and SQLFluff                                         |
| `lua`, `kotlin`, `scala`                                              | StyLua/Luacheck, ktlint, and Scalafmt                           |
| `csharp:lint`, `vbnet:lint`                                           | .NET whitespace and formatting diagnostics                      |
| `php:lint`, `ruby:lint`, `perl:lint`                                  | PHP_CodeSniffer, RuboCop, and Perl::Critic                      |
| `dart:analysis`, `swift:lint`, `powershell:lint`                      | Dart Analyzer, SwiftLint, and the PowerShell syntax parser      |
| `clojure:lint`, `groovy:lint`, `r:lint`, `raku:lint`                  | clj-kondo, npm-groovy-lint, lintr, and Raku syntax checking     |
| `salesforce:lint`                                                     | PMD for Apex `.cls` and `.trigger` files                        |
| `protobuf:lint`, `xml:lint`, `dotenv:lint`                            | protolint, xmllint, and dotenv-linter                           |
| `terraform`, `schema:check`, `kubernetes:check`                       | OpenTofu formatting, JSON Schema, and Kubernetes object checks  |

```sh
quality tools list
quality tools add cpp java
quality tools add rust:analysis
```

For offline installation, keep the installer, host bundle, `offline-images.json`,
selected archives and `SHA256SUMS` together. Older bundles include the archive
index internally. Verify the files before installing. Both commands below
use local images or verified archives only.

```sh
sha256sum -c SHA256SUMS
sh install.sh --bundle ./quality-linux-x86_64.tar.gz --tools cpp,java
quality tools add rust:analysis --from /path/to/release-assets
```

## Check a local change

```sh
quality quick -- src/app.py README.md src/main.cpp
quality quick --fix --json -- src/app.py README.md src/main.cpp
quality check --capability rust:analysis -- crate/src/lib.rs
quality lint-all -- go-service/main.go
```

Pass files relative to the project or worktree root and quote paths with spaces.
Use `--project /path/to/project` before the subcommand to target another checkout.
Quality groups the requested work by installed image and returns one report.
Ordinary checks use read-only project mounts and run without network by default.

`quick` supports JavaScript modules (`.mjs`, `.cjs`), TypeScript modules (`.mts`,
`.cts`), MDX, JSONC, `.htm`, and the `.cxx`, `.hh`, and `.hxx` C++ extensions.
Core also formats `.bash` files and extensionless scripts with a Shell shebang.

`quick --fix` verifies coverage for the entire selection before any formatter
writes. Results use these exit codes:

- **0** means the requested checks ran and passed.
- **1** means the checks found issues.
- **2** means coverage is incomplete. JSON includes `missing_components` with
  affected files or module manifests and the installation command.

| Command                            | Scope                                                                   |
| ---------------------------------- | ----------------------------------------------------------------------- |
| `quick` / `quick --fix`            | File-level checks and formatting for explicit paths                     |
| `format-check` / `format`          | Formatting only, with file and directory selection                      |
| `check`                            | Text and syntax checks, Ruff, Pyright, and Rust format checks           |
| `check --capability NAME`          | A specific analysis or lint check. Repeat the option to select more.    |
| `lint-all`                         | All checks applicable to the selection, including module-level analysis |
| `hygiene`, `type-check`, `go-vet`  | Text and syntax checks, Pyright, or Go vet                              |
| `tools list`, `doctor`, `versions` | Component inventory, install health, and installed tool versions        |

`check`, `lint-all`, and the formatting commands accept directories and discover
project files when paths are omitted. Set project exclusions in `quality.toml`:

```toml
[quality]
exclude = ["external", "docs/archive", "tests/fixtures/malformed.json"]
```

Tools use native project settings. Type checks and compiled-language analysis
still need the project's dependencies. Cargo Clippy uses `--locked`.
The [MegaLinter example](examples/.mega-linter.yml) shows how to pair local
checks with CI using the same Ruff rules and version.

### JavaScript and TypeScript analysis

Install the optional components and run the checks:

```sh
quality tools add javascript:lint typescript:types
quality check --capability javascript:lint -- src/app.mjs
quality check --capability typescript:types -- src/app.ts
```

ESLint uses `eslint.config.*`, a file-based `.eslintrc` configuration, or
`package.json` with `eslintConfig`. It can lint TypeScript and Vue when the
project configures the corresponding parsers. TypeScript
uses the nearest `tsconfig.json`, or the `tsconfig*.json` file you pass in, and
resolves project references without leaving generated files. Both checks use
the project's installed tool and dependencies when present. `lint-all` applies
these checks to selected files with applicable configs. `quick` still uses
Prettier for JavaScript and TypeScript formatting.

### Optional language and schema checks

Install the components you want, then select the files changed in your task.

```sh
quality tools add sql lua java:lint terraform
quality check --capability sql:lint -- migrations/001.sql
quality --component sql run sqlfluff format migrations/001.sql
quality check --capability java:lint -- src/Main.java
quality quick --fix -- nvim/init.lua modules/network/main.tf
```

Use the project's `.sqlfluff` or `pyproject.toml` to set the SQL dialect.
Checkstyle discovers `checkstyle.xml`, `config/checkstyle/checkstyle.xml`, and
`.checkstyle.xml`. Explicit `java:lint` uses Checkstyle's Sun rules when no
project config is found. Scala uses the project's `.scalafmt.conf` with the
bundled Scalafmt version. Format-only checkers are listed in `tools list`.

Bind JSON, YAML, or Kubernetes files to schemas stored in your project when you
want validation to run offline. The first matching pattern supplies the schema
file or directory, and kubeconform resolves names such as `configmap-v1.json`.

```toml
[quality.schemas]
"config/*.yaml" = "schemas/settings.json"

[quality.kubernetes]
"deploy/*.yaml" = "schemas/kubernetes"
```

```sh
quality tools add schema kubernetes
quality check --capability schema:check -- config/local.yaml
quality check --capability kubernetes:check -- deploy/service.yaml
```

## Run tools directly

`run` and `shell` use the Core image by default. Select an installed component or
give an explicit Docker image:

```sh
quality --component java run google-java-format --version
quality --component go:analysis shell
quality --image my-quality-image:local shell
```

## Select a local Docker engine

By default, Quality uses the Docker CLI's current context and runs containers
with your UID and GID. To use a separate local engine, set `socket` in
`~/.config/quality/docker.toml` (under `$XDG_CONFIG_HOME` when set).
`QUALITY_DOCKER_CONFIG` selects another trusted user configuration file.

```toml
socket = "/path/to/docker.sock"
```

The CLI, installer, builds and release scripts use this socket even when
the shell selects a different Docker context. Run `quality doctor` to check
the connection and Docker data directory. All other settings are optional.
Use absolute paths.

- `user` sets the container user. For a rootless engine that maps container
  root to your account, set `user = "0:0"` so tools can write caches and
  format files.
- `prepare` names a trusted local executable. Quality runs it with the socket
  path as its only argument before using Docker or its cache. A nonzero exit
  stops the command. Keep host setup here and out of project `quality.toml`.
- `data_root` sets the expected Docker data directory for `quality doctor`.
- `cache_root` holds temporary work and downloads. It also supplies defaults
  for release staging (`release-staging/vVERSION`) and source caching
  (`debian-sources`). Explicit script arguments take precedence.
- `manifest` points a source checkout at a trusted `release-images.json`.
  A checkout can use a different CLI release with compatible toolchain
  versions. Local builds take precedence in checkouts. Installed releases
  use their bundled manifest. `quality doctor` shows the selected image ID,
  provider, version and any local override.
- `auto_install = true` allows checks, formatting, `run` and `shell` to fetch
  missing components from the manifest. This is off by default. Downloads
  run on the host, independently of the container network setting.

## Migrate from 0.0.2

Full reports retain `version` for the host and use `report_version: 1` for
the JSON schema. Existing consumers can keep reading `status`, `checked`,
`files` and `diagnostics`. A check in `checks` contains its targets, status
and zero-based indexes into `diagnostics`. For explicit inputs, `coverage`
counts requested, completed, partial and uncovered files separately from
targets. Three Go inputs in one module can have `completed: 3`, `targets: 1`
and the historical `checked: 1`. Module completion means the tool ran on
that module. Native formatter ignores in format-only mode remain allowed.

Explicit excluded, binary and inapplicable files now give exit 2, even when
other files pass or have findings. Directory discovery skips inapplicable
files. Automatic `lint-all` lists missing TypeScript and ESLint configuration
in `not_run`. Request `typescript:types` explicitly to require type checking.
For CI, preserve both kinds of failure and save the report even on exit 2.

```sh
status=0
quality check --json --capability python:types -- src/app.py >result.json || status=$?
case "$status" in
  0) echo "Checks passed" ;;
  1) echo "Review the diagnostics" ;;
  2) echo "Inspect coverage and diagnostics before retrying" ;;
esac
exit "$status"
```

Reinstall the same bundle to restore missing managed files. The installer
preserves custom Skills and configuration. To roll back, rerun the previous
version's installer with its matching bundle and images. Keep old versions
and the sources referenced by each release. Version 0.0.1 follows the Docker
CLI context and uses the host UID directly. Use a standard rootful engine
for that version. Its Ruff cache can fail on a rootless engine.

## Build and package

```sh
./quality build-core
./quality tools add cpp java rust
./quality build
QUALITY_DOCKER_TESTS=1 python3 -m unittest discover -s tests -v
```

Use `./quality build COMPONENT` for an affected component. The CLI ships
its worker and mounts it read-only for both installed and source runs.
Use a fresh staging directory for every release. The commands below describe
the release process for maintainers. A push publishes images to the registry.

For a host-only update, use a previously verified OCI manifest. No Docker
engine, image export or push is needed. Keep the referenced source indexes
and their assets available.

```sh
python3 scripts/package-release.py --manifest "$previous/release-images.json" --output "$stage"
```

For the first registry migration, build all components or pass their exact
image references as overrides. Collect sources against the staged identities.
An optional `--reuse-sources /path/to/public-v0.0.1` on the source command
checks the old archive checksums and compares package contents before reuse.

```sh
registry=ghcr.io/jiuhao47/quality
python3 scripts/package-release.py --output "$stage" --push-registry "$registry"
python3 scripts/debian-sources.py --output "$stage" --cache "$cache"
(cd "$stage" && sha256sum -c SHA256SUMS)
```

For a component update, supply the last OCI manifest and only the changed
components. Rebuild dependents if their base changed. Verify all image digests
with anonymous pulls on linux/amd64 and check the source links before making
the installer and its matching assets public. Keep the previous download
available until a clean public install succeeds.

```sh
./quality build prettier
python3 scripts/package-release.py --output "$stage" --manifest "$previous/release-images.json" \
  --push-registry "$registry" --prettier quality-prettier:local
python3 scripts/debian-sources.py --output "$stage" --cache "$cache"
```

For offline delivery, export Core and the requested tools on a connected
machine. Use the original installer, host bundle and manifest together.
Include the generated source materials and checksums.

```sh
python3 scripts/package-release.py --manifest "$stage/release-images.json" --offline markdown --output "$offline"
python3 scripts/debian-sources.py --manifest "$offline/offline-images.json" --output "$offline" --cache "$cache"
(cd "$offline" && sha256sum -c SHA256SUMS)
```

See [third-party software](THIRD_PARTY.md) for source and license locations.

Quality is Apache-2.0. See the [license](LICENSE) and [origin](ORIGIN.md).
