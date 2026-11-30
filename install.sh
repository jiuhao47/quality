#!/bin/sh
set -eu

version=0.0.1
base="https://github.com/jiuhao47/quality/releases/download/v$version"
if [ "${1:-}" = --help ]; then
	printf '%s\n' 'Usage: sh install.sh [--with-full] [--tools markdown,rust] [--agents codex,claude-code,opencode]'
	exit 0
fi
if [ "$(uname -s):$(uname -m)" != Linux:x86_64 ]; then
	printf 'Quality v%s supports Linux x86-64.\n' "$version" >&2
	exit 1
fi
if ! command -v python3 >/dev/null || ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
	printf '%s\n' 'Install Python 3.11 or newer, then rerun the installer.' >&2
	exit 1
fi
if ! command -v docker >/dev/null || ! docker info --format '{{.ServerVersion}}' >/dev/null; then
	printf '%s\n' 'Start a local Docker Engine you can access, then rerun the installer.' >&2
	exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
if [ "${1:-}" = --bundle ]; then
	bundle=${2:?Expected a local release bundle}
	shift 2
	set -- --image-dir "$(dirname "$bundle")" "$@"
else
	bundle="$work/package.tar.gz"
	curl -fLSs --retry 2 "$base/quality-linux-x86_64.tar.gz" -o "$bundle"
fi
tar -xzf "$bundle" -C "$work"
python3 "$work/install.py" "$@"
