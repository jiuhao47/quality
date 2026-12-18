# Working on Quality

Use `./quality --project /absolute/project quick -- FILE...` for checks.
Pass the files changed in this round and use `--fix` when formatting is authorized.

Build an affected component with `./quality build COMPONENT`. Build the complete
set with `./quality build`. Run the integration suite with
`QUALITY_DOCKER_TESTS=1 python3 -m unittest discover -s tests`.

Use `./quality doctor` to check the Docker engine and storage. Use the Quality
entry points for builds and releases. They honor the user's optional Docker
configuration, which can select a different engine from the shell.

When staging a release with `scripts/package-release.py` and
`scripts/debian-sources.py`, pass `--output` to both and `--cache` to the
source collector unless `cache_root` is configured. Leave existing release
bundles in place.
