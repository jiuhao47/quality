# Third-party software

Quality source and build recipes use Apache-2.0. The packages and tools
inside the Linux Docker images retain their upstream licenses.

- **Debian packages.** The images retain Debian's copyright and license files
  under `/usr/share/doc` and `/usr/share/common-licenses`. Each image's
  `*-debian-packages.tsv` release asset lists its installed binary and source
  package versions. Each registry entry in
  `release-images.json` links to a versioned source index via `sources`.
  Its `files` map gives download locations and SHA-256 checksums for the
  corresponding `debian-sources-*.tar` archives and package tables.
  Offline exports provide a local index and source archives. Each package directory
  contains its Debian source control file, upstream tarballs and Debian
  packaging files. The packages are unmodified Debian binaries.
- **Go and Go tools.** The Go LICENSE and PATENTS files and the licenses of
  linked modules are under `/usr/local/share/quality/licenses`.
  The recorded module paths and versions identify their exact sources.
  The Go toolchain comes from the [official Go distribution](https://go.dev/dl/).
- **Python runtimes and tools.** CPython ships its license in the standard
  library or Debian's copyright directory. Pip-installed tools retain package
  license metadata under their `*.dist-info` directories.
- **Prettier and other npm packages.** Licenses and upstream notices are in the
  npm package directories under `/usr/local/lib/node_modules`. The Prettier,
  Pyright, ESLint, and TypeScript components include the Node.js distribution
  license under `/usr/local/share/quality/licenses`.
  The same-version [Node.js source distribution](https://nodejs.org/dist/) is
  identified by `node --version`.
- **Rust.** The Rust formatting and analysis components include compiler
  licenses under `/opt/rustfmt/licenses`. Rust publishes source archives for
  the Dockerfile's `RUST_VERSION` at [static.rust-lang.org/dist](https://static.rust-lang.org/dist/).
- **Hadolint and google-java-format.** Hadolint's license is installed under
  `/usr/local/share/quality/licenses`. Its corresponding source is included
  in `hadolint-2.12.0-source.tar.gz`. google-java-format includes upstream
  and dependency licenses under its JAR's `META-INF` directory.
- **Checkstyle.** The Checkstyle JAR includes its LGPL-2.1 license and bundled
  dependency notices under `META-INF`. The corresponding upstream source is
  provided in `checkstyle-10.26.1-source.tar.gz`.
- **Optional language tools.** The downloaded executables and runtimes use
  their upstream versions in the Dockerfile. Their sources and notices are
  available from the corresponding releases for [StyLua](https://github.com/JohnnyMorganz/StyLua/releases),
  [Checkstyle](https://github.com/checkstyle/checkstyle/releases),
  [ktlint](https://github.com/pinterest/ktlint/releases),
  [clj-kondo](https://github.com/clj-kondo/clj-kondo/releases),
  [dotenv-linter](https://github.com/dotenv-linter/dotenv-linter/releases),
  [OpenTofu](https://github.com/opentofu/opentofu/releases),
  [Dart](https://github.com/dart-lang/sdk/tags),
  [.NET](https://github.com/dotnet/dotnet/releases),
  [PowerShell](https://github.com/PowerShell/PowerShell/releases),
  [SwiftLint](https://github.com/realm/SwiftLint/releases),
  [PMD](https://github.com/pmd/pmd/releases), and
  [Scalafmt](https://github.com/scalameta/scalafmt/releases). Runtime releases
  carry their packaged license files. Downloaded binaries outside a runtime
  carry notices under `/usr/local/share/quality/licenses` or inside their JARs.

The [Dockerfile](Dockerfile) records how the tools are assembled. The release
manifest identifies the exact exported images.
