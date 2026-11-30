ARG QUALITY_VERSION=0.0.1
ARG PYRIGHT_VERSION=1.1.414
ARG GO_VERSION=1.26.9
ARG RUST_VERSION=1.98.1
ARG RUFF_VERSION=0.14.2
ARG PRETTIER_VERSION=3.6.2
ARG SHFMT_VERSION=3.11.0
FROM golang:${GO_VERSION}-bookworm AS go-toolchain

FROM node:22-bookworm-slim AS node-toolchain
RUN node -e 'fetch("https://raw.githubusercontent.com/nodejs/node/" + process.version + "/LICENSE").then(result => { if (!result.ok) throw Error(result.status); return result.text(); }).then(license => require("fs").writeFileSync("/node-LICENSE", license))'

FROM node-toolchain AS prettier-package
ARG PRETTIER_VERSION
RUN npm install --global --no-audit --no-fund "prettier@${PRETTIER_VERSION}"

FROM node-toolchain AS pyright-package
ARG PYRIGHT_VERSION
RUN npm install --global --no-audit --no-fund "pyright@${PYRIGHT_VERSION}"

FROM rust:${RUST_VERSION}-bookworm AS rustfmt-package
RUN rustup component add rustfmt \
    && binary="$(rustup which rustfmt)" \
    && toolchain="$(dirname "$(dirname "$binary")")" \
    && mkdir -p /out/bin /out/lib /out/licenses \
    && cp "$binary" /out/bin/ \
    && cp "$toolchain"/lib/librustc_driver*.so "$toolchain"/lib/libLLVM.so.* /out/lib/ \
    && cp -R "$toolchain"/share/doc/rust/COPYRIGHT* "$toolchain"/share/doc/rust/licenses /out/licenses/

FROM go-toolchain AS shfmt
ARG SHFMT_VERSION
COPY scripts/go-notices.sh /tmp/go-notices.sh
RUN CGO_ENABLED=0 GOBIN=/out go install "mvdan.cc/sh/v3/cmd/shfmt@v${SHFMT_VERSION}" \
    && sh /tmp/go-notices.sh /notices /out/shfmt

FROM python:3.12-slim-bookworm AS core-runtime
ARG RUFF_VERSION
ARG QUALITY_VERSION
LABEL org.opencontainers.image.version="${QUALITY_VERSION}"
COPY --from=go-toolchain /usr/local/go/bin/gofmt /usr/local/bin/gofmt
COPY --from=shfmt /out/shfmt /usr/local/bin/shfmt
COPY --from=shfmt /notices /usr/local/share/quality/licenses
RUN pip install --no-cache-dir "ruff==${RUFF_VERSION}" \
    && mkdir -p /quality-work
WORKDIR /workspace

FROM scratch AS worker-files
COPY quality.py quality_images.py quality-ts-check.cjs LICENSE THIRD_PARTY.md /opt/quality/

FROM core-runtime AS core
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS node-runtime
COPY --from=node-toolchain /node-LICENSE /usr/local/share/quality/licenses/node-LICENSE
COPY --from=node-toolchain /usr/local/bin/node /usr/local/bin/node

FROM node-runtime AS prettier
COPY --from=prettier-package /usr/local/lib/node_modules/prettier /usr/local/lib/node_modules/prettier
RUN ln -s ../lib/node_modules/prettier/bin/prettier.cjs /usr/local/bin/prettier
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM node-runtime AS python-types
COPY --from=pyright-package /usr/local/lib/node_modules/pyright /usr/local/lib/node_modules/pyright
RUN ln -s ../lib/node_modules/pyright/index.js /usr/local/bin/pyright
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM node-toolchain AS eslint-package
ARG ESLINT_VERSION=9.39.1
RUN npm install --global --no-audit --no-fund "eslint@${ESLINT_VERSION}"

FROM node-runtime AS javascript-lint
COPY --from=eslint-package /usr/local/lib/node_modules/eslint /usr/local/lib/node_modules/eslint
RUN ln -s ../lib/node_modules/eslint/bin/eslint.js /usr/local/bin/eslint
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM node-toolchain AS typescript-package
ARG TYPESCRIPT_VERSION=5.9.3
RUN npm install --global --no-audit --no-fund "typescript@${TYPESCRIPT_VERSION}"

FROM node-runtime AS typescript-types
COPY --from=typescript-package /usr/local/lib/node_modules/typescript /usr/local/lib/node_modules/typescript
RUN ln -s ../lib/node_modules/typescript/bin/tsc /usr/local/bin/tsc
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS rustfmt-runtime
COPY --from=rustfmt-package /out/ /opt/rustfmt/
ENV PATH="/opt/rustfmt/bin:${PATH}"

FROM rustfmt-runtime AS rustfmt
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS cpp-format
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends clang-format \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS cpp-analysis
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends cppcheck \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS shell-lint-runtime
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends shellcheck \
    && rm -rf /var/lib/apt/lists/*

FROM shell-lint-runtime AS shell-lint
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS yaml-lint
ARG YAMLLINT_VERSION=1.37.1
RUN pip install --no-cache-dir "yamllint==${YAMLLINT_VERSION}"
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM node-toolchain AS markdownlint-package
ARG MARKDOWNLINT_VERSION=0.14.0
RUN npm install --global --no-audit --no-fund "markdownlint-cli2@${MARKDOWNLINT_VERSION}"

FROM node-runtime AS markdown-lint
COPY --from=markdownlint-package /usr/local/lib/node_modules/markdownlint-cli2 /usr/local/lib/node_modules/markdownlint-cli2
RUN ln -s ../lib/node_modules/markdownlint-cli2/markdownlint-cli2.js /usr/local/bin/markdownlint-cli2
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS java-format-package
ARG GOOGLE_JAVA_FORMAT_VERSION=1.28.0
RUN python3 -c 'import urllib.request as r, sys; r.urlretrieve(*sys.argv[1:])' \
        "https://github.com/google/google-java-format/releases/download/v${GOOGLE_JAVA_FORMAT_VERSION}/google-java-format-${GOOGLE_JAVA_FORMAT_VERSION}-all-deps.jar" \
        /google-java-format.jar

FROM core-runtime AS hadolint-package
ARG HADOLINT_VERSION=2.12.0
RUN set -eu; \
    case "$(dpkg --print-architecture)" in amd64) arch=x86_64 ;; arm64) arch=arm64 ;; *) exit 1;; esac; \
    python3 -c 'import urllib.request as r, sys; r.urlretrieve(*sys.argv[1:])' \
        "https://github.com/hadolint/hadolint/releases/download/v${HADOLINT_VERSION}/hadolint-Linux-$arch" /hadolint; \
    python3 -c 'import urllib.request as r, sys; r.urlretrieve(*sys.argv[1:])' \
        "https://raw.githubusercontent.com/hadolint/hadolint/v${HADOLINT_VERSION}/LICENSE" /hadolint-LICENSE; \
    chmod 0755 /hadolint

FROM core-runtime AS dockerfile-lint
COPY --from=hadolint-package /hadolint /usr/local/bin/hadolint
COPY --from=hadolint-package /hadolint-LICENSE /usr/local/share/quality/licenses/hadolint-LICENSE
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS java-runtime
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends default-jre-headless \
    && rm -rf /var/lib/apt/lists/*
FROM java-runtime AS java-format
COPY --from=java-format-package /google-java-format.jar /usr/local/share/google-java-format.jar
RUN printf '%s\n' '#!/bin/sh' 'exec java -jar /usr/local/share/google-java-format.jar "$@"' \
        > /usr/local/bin/google-java-format \
    && chmod 0755 /usr/local/bin/google-java-format
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM go-toolchain AS go-analysis-package
ARG STATICCHECK_VERSION=2026.2.2
COPY scripts/go-notices.sh /tmp/go-notices.sh
RUN CGO_ENABLED=0 GOBIN=/out/bin go install "honnef.co/go/tools/cmd/staticcheck@${STATICCHECK_VERSION}" \
    && sh /tmp/go-notices.sh /out/licenses /out/bin/staticcheck

FROM core-runtime AS go-analysis
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends gcc git libc6-dev \
    && rm -rf /var/lib/apt/lists/*
COPY --from=go-toolchain /usr/local/go /usr/local/go
COPY --from=go-analysis-package /out/bin/staticcheck /usr/local/bin/staticcheck
COPY --from=go-analysis-package /out/licenses/ /usr/local/share/quality/licenses/
ENV PATH="/usr/local/go/bin:${PATH}"
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM rust:${RUST_VERSION}-bookworm AS clippy-package
RUN rustup component add clippy \
    && toolchain="$(dirname "$(dirname "$(rustup which rustc)")")" \
    && mkdir -p /out/bin /out/lib \
    && for tool in rustc rustdoc cargo cargo-clippy clippy-driver; do cp "$toolchain/bin/$tool" /out/bin/; done \
    && cp -R "$toolchain/lib/rustlib" /out/lib/

FROM rustfmt-runtime AS rust-analysis
# hadolint ignore=DL3008
RUN apt-get update \
    && apt-get install --yes --no-install-recommends gcc g++ git libc6-dev make pkg-config \
    && rm -rf /var/lib/apt/lists/*
COPY --from=clippy-package /out/ /opt/rustfmt/
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM go-toolchain AS actionlint-package
ARG ACTIONLINT_VERSION=1.7.7
COPY scripts/go-notices.sh /tmp/go-notices.sh
RUN CGO_ENABLED=0 GOBIN=/out/bin go install "github.com/rhysd/actionlint/cmd/actionlint@v${ACTIONLINT_VERSION}" \
    && sh /tmp/go-notices.sh /out/licenses /out/bin/actionlint

FROM shell-lint-runtime AS github-actions-lint
ARG ZIZMOR_VERSION=1.29.0
RUN pip install --no-cache-dir "zizmor==${ZIZMOR_VERSION}"
COPY --from=actionlint-package /out/bin/actionlint /usr/local/bin/actionlint
COPY --from=actionlint-package /out/licenses/ /usr/local/share/quality/licenses/
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS sql
ARG SQLFLUFF_VERSION=3.4.2
RUN pip install --no-cache-dir "sqlfluff==${SQLFLUFF_VERSION}"
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS schema
ARG CHECK_JSONSCHEMA_VERSION=0.34.0
RUN pip install --no-cache-dir "check-jsonschema==${CHECK_JSONSCHEMA_VERSION}"
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS lua
ARG STYLUA_VERSION=2.3.1
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends lua-check \
    && rm -rf /var/lib/apt/lists/*
ADD https://github.com/JohnnyMorganz/StyLua/releases/download/v${STYLUA_VERSION}/stylua-linux-x86_64.zip /tmp/stylua.zip
ADD --chmod=0644 https://raw.githubusercontent.com/JohnnyMorganz/StyLua/v${STYLUA_VERSION}/LICENSE.md /usr/local/share/quality/licenses/stylua-LICENSE.md
RUN python3 -m zipfile -e /tmp/stylua.zip /tmp/stylua \
    && install /tmp/stylua/stylua /usr/local/bin/stylua && rm -rf /tmp/stylua*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM java-runtime AS java-lint
ARG CHECKSTYLE_VERSION=10.26.1
ADD https://github.com/checkstyle/checkstyle/releases/download/checkstyle-${CHECKSTYLE_VERSION}/checkstyle-${CHECKSTYLE_VERSION}-all.jar /usr/local/share/checkstyle.jar
RUN chmod 0644 /usr/local/share/checkstyle.jar \
    && printf '%s\n' '#!/bin/sh' 'exec java -jar /usr/local/share/checkstyle.jar "$@"' > /usr/local/bin/checkstyle \
    && chmod 0755 /usr/local/bin/checkstyle
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM java-runtime AS kotlin
ARG KTLINT_VERSION=1.7.1
ADD --chmod=0755 https://github.com/pinterest/ktlint/releases/download/${KTLINT_VERSION}/ktlint /usr/local/bin/ktlint
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS xml
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends libxml2-utils \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS php
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends php-cli php-codesniffer \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS perl
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends libperl-critic-perl \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS ruby
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends rubocop \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS r
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends r-base-core r-cran-lintr \
    && rm -rf /var/lib/apt/lists/*
COPY --chmod=0755 scripts/quality-r-check /usr/local/bin/quality-r-check
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS raku
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends rakudo \
    && rm -rf /var/lib/apt/lists/*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM go-toolchain AS protobuf-package
ARG PROTOLINT_VERSION=0.55.6
COPY scripts/go-notices.sh /tmp/go-notices.sh
RUN CGO_ENABLED=0 GOBIN=/out/bin go install \
        -ldflags "-X github.com/yoheimuta/protolint/internal/cmd.version=${PROTOLINT_VERSION}" \
        "github.com/yoheimuta/protolint/cmd/protolint@v${PROTOLINT_VERSION}" \
    && sh /tmp/go-notices.sh /out/licenses /out/bin/protolint

FROM core-runtime AS protobuf
COPY --from=protobuf-package /out/bin/protolint /usr/local/bin/protolint
COPY --from=protobuf-package /out/licenses/ /usr/local/share/quality/licenses/
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM go-toolchain AS kubernetes-package
ARG KUBECONFORM_VERSION=0.7.0
COPY scripts/go-notices.sh /tmp/go-notices.sh
RUN CGO_ENABLED=0 GOBIN=/out/bin go install -ldflags "-X main.version=v${KUBECONFORM_VERSION}" \
        "github.com/yannh/kubeconform/cmd/kubeconform@v${KUBECONFORM_VERSION}" \
    && sh /tmp/go-notices.sh /out/licenses /out/bin/kubeconform

FROM core-runtime AS kubernetes
COPY --from=kubernetes-package /out/bin/kubeconform /usr/local/bin/kubeconform
COPY --from=kubernetes-package /out/licenses/ /usr/local/share/quality/licenses/
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS clojure
ARG CLJ_KONDO_VERSION=2025.10.23
ADD https://github.com/clj-kondo/clj-kondo/releases/download/v${CLJ_KONDO_VERSION}/clj-kondo-${CLJ_KONDO_VERSION}-linux-amd64.zip /tmp/clj-kondo.zip
ADD --chmod=0644 https://raw.githubusercontent.com/clj-kondo/clj-kondo/v${CLJ_KONDO_VERSION}/LICENSE /usr/local/share/quality/licenses/clj-kondo-LICENSE
RUN python3 -m zipfile -e /tmp/clj-kondo.zip /tmp/clj-kondo \
    && install /tmp/clj-kondo/clj-kondo /usr/local/bin/clj-kondo && rm -rf /tmp/clj-kondo*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS dotenv
ARG DOTENV_LINTER_VERSION=3.3.0
ADD https://github.com/dotenv-linter/dotenv-linter/releases/download/v${DOTENV_LINTER_VERSION}/dotenv-linter-linux-x86_64.tar.gz /tmp/dotenv-linter.tar.gz
ADD --chmod=0644 https://raw.githubusercontent.com/dotenv-linter/dotenv-linter/v${DOTENV_LINTER_VERSION}/LICENSE /usr/local/share/quality/licenses/dotenv-linter-LICENSE
RUN mkdir /tmp/dotenv-linter && tar -xzf /tmp/dotenv-linter.tar.gz -C /tmp/dotenv-linter \
    && install "$(find /tmp/dotenv-linter -name dotenv-linter -type f)" /usr/local/bin/dotenv-linter \
    && rm -rf /tmp/dotenv-linter*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS terraform
ARG OPENTOFU_VERSION=1.10.6
ADD https://github.com/opentofu/opentofu/releases/download/v${OPENTOFU_VERSION}/tofu_${OPENTOFU_VERSION}_linux_amd64.zip /tmp/tofu.zip
RUN python3 -m zipfile -e /tmp/tofu.zip /tmp/tofu \
    && install /tmp/tofu/tofu /usr/local/bin/tofu \
    && install -m 0644 /tmp/tofu/LICENSE /usr/local/share/quality/licenses/opentofu-LICENSE \
    && rm -rf /tmp/tofu*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM node-toolchain AS groovy-lint-package
ARG NPM_GROOVY_LINT_VERSION=19.0.1
RUN npm install --global --no-audit --no-fund "npm-groovy-lint@${NPM_GROOVY_LINT_VERSION}"

FROM java-runtime AS groovy
COPY --from=node-toolchain /node-LICENSE /usr/local/share/quality/licenses/node-LICENSE
COPY --from=node-toolchain /usr/local/bin/node /usr/local/bin/node
COPY --from=groovy-lint-package /usr/local/lib/node_modules/npm-groovy-lint /usr/local/lib/node_modules/npm-groovy-lint
RUN ln -s ../lib/node_modules/npm-groovy-lint/lib/index.js /usr/local/bin/npm-groovy-lint
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM dart:3.9.4-sdk AS dart-sdk

FROM core-runtime AS dart
COPY --from=dart-sdk /usr/lib/dart /usr/lib/dart
ENV PATH="/usr/lib/dart/bin:${PATH}"
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS dotnet-package
ARG DOTNET_SDK_VERSION=8.0.416
ADD https://dotnetcli.blob.core.windows.net/dotnet/Sdk/${DOTNET_SDK_VERSION}/dotnet-sdk-${DOTNET_SDK_VERSION}-linux-x64.tar.gz /tmp/dotnet.tar.gz
RUN mkdir /out \
    && tar -xzf /tmp/dotnet.tar.gz -C /out ./dotnet ./host ./shared/Microsoft.NETCore.App \
        ./LICENSE.txt ./ThirdPartyNotices.txt "./sdk/${DOTNET_SDK_VERSION}/DotnetTools/dotnet-format" \
    && mv "/out/sdk/${DOTNET_SDK_VERSION}/DotnetTools/dotnet-format" /out/format \
    && rm -rf /out/sdk

FROM core-runtime AS dotnet
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends libicu72 libssl3 libgssapi-krb5-2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=dotnet-package /out/ /usr/share/dotnet/
RUN printf '%s\n' '#!/bin/sh' 'exec /usr/share/dotnet/dotnet /usr/share/dotnet/format/dotnet-format.dll "$@"' \
        > /usr/local/bin/dotnet-format && chmod 0755 /usr/local/bin/dotnet-format
ENV DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_NOLOGO=1
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS powershell
ARG POWERSHELL_VERSION=7.4.13
# hadolint ignore=DL3008
RUN apt-get update && apt-get install --yes --no-install-recommends libicu72 libssl3 libgssapi-krb5-2 \
    && rm -rf /var/lib/apt/lists/*
ADD https://github.com/PowerShell/PowerShell/releases/download/v${POWERSHELL_VERSION}/powershell-${POWERSHELL_VERSION}-linux-x64.tar.gz /tmp/powershell.tar.gz
RUN mkdir /opt/powershell && tar -xzf /tmp/powershell.tar.gz -C /opt/powershell \
    && rm /tmp/powershell.tar.gz && chmod 0755 /opt/powershell/pwsh \
    && ln -s /opt/powershell/pwsh /usr/local/bin/pwsh
COPY --chmod=0755 scripts/quality-powershell-check /usr/local/bin/quality-powershell-check
COPY scripts/powershell-check.ps1 /opt/powershell/quality-check.ps1
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS swift
ARG SWIFTLINT_VERSION=0.65.1
ADD https://github.com/realm/SwiftLint/releases/download/${SWIFTLINT_VERSION}/swiftlint_linux_amd64.zip /tmp/swiftlint.zip
ADD --chmod=0644 https://raw.githubusercontent.com/realm/SwiftLint/${SWIFTLINT_VERSION}/LICENSE /usr/local/share/quality/licenses/swiftlint-LICENSE
RUN python3 -m zipfile -e /tmp/swiftlint.zip /tmp/swiftlint \
    && install "$(find /tmp/swiftlint -name swiftlint-static -type f)" /usr/local/bin/swiftlint \
    && rm -rf /tmp/swiftlint*
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM java-runtime AS pmd
ARG PMD_VERSION=7.16.0
ADD https://github.com/pmd/pmd/releases/download/pmd_releases%2F${PMD_VERSION}/pmd-dist-${PMD_VERSION}-bin.zip /tmp/pmd.zip
RUN python3 -m zipfile -e /tmp/pmd.zip /opt \
    && mv "/opt/pmd-bin-${PMD_VERSION}" /opt/pmd \
    && chmod 0755 /opt/pmd/bin/pmd \
    && ln -s /opt/pmd/bin/pmd /usr/local/bin/pmd && rm /tmp/pmd.zip
COPY --chmod=0755 scripts/quality-pmd-check /usr/local/bin/quality-pmd-check
COPY --link --from=worker-files /opt/quality/ /opt/quality/

FROM core-runtime AS scala
ARG SCALAFMT_VERSION=3.11.5
ADD --chmod=0755 https://github.com/scalameta/scalafmt/releases/download/v${SCALAFMT_VERSION}/scalafmt-linux-musl /usr/local/bin/scalafmt
ADD --chmod=0644 https://raw.githubusercontent.com/scalameta/scalafmt/v${SCALAFMT_VERSION}/LICENCE.md /usr/local/share/quality/licenses/scalafmt-LICENSE.md
COPY --link --from=worker-files /opt/quality/ /opt/quality/
