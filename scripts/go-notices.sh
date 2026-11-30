#!/bin/sh
set -eu

destination=$1
shift
mkdir -p "$destination/go"
cp "$(go env GOROOT)/LICENSE" "$(go env GOROOT)/PATENTS" "$destination/go/"
for tool in "$@"; do
	go version -m "$tool" >"$destination/$(basename "$tool").modules"
	awk '$1 == "dep" || $1 == "mod" {print $2, $3}' "$destination/$(basename "$tool").modules" |
		while read -r module version; do
			directory=$(go mod download -json "$module@$version" | python3 -c 'import json, sys; print(json.load(sys.stdin)["Dir"])')
			target="$destination/modules/$module@$version"
			mkdir -p "$target"
			for notice in "$directory"/LICENSE* "$directory"/COPYING* "$directory"/NOTICE* "$directory"/COPYRIGHT* "$directory"/PATENTS*; do
				if [ -f "$notice" ]; then
					cp "$notice" "$target/"
				fi
			done
		done
done
