# Origin

Extracted from the local DiffRay repository on 2026-11-26.

- Source: DiffRay
- Source HEAD: `3d66947fecf801656af09086ee1865be37f2ef60`
- Toolchain recipe: `tools/quality/Dockerfile`
- Formatting and static-check behavior: `tools/quality.py`
- Reference: `docs/guides/code-quality.md`
- Initially reused image: `diffray-quality:2026-10`
- Image ID: `sha256:5508433fc5c4222e4e76cb4faea52f3ab895ad8c6a3a50a4f17df7241c8e1413`

The standalone runner selects the target project at runtime. It does not import
DiffRay or call its Target Factory, generated Go harnesses, documentation gate,
or fixed Rust manifests. Those project-specific checks remain in DiffRay.
The DiffRay owner authorized release of the extracted project code and build
recipe. Quality is distributed under [Apache-2.0](LICENSE). This release
does not apply a license to the rest of DiffRay. Bundled software keeps its own
licenses. See [Third-party software](THIRD_PARTY.md).
